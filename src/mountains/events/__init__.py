from __future__ import annotations

import datetime
import logging
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import Connection

from flask import (
    Blueprint,
    abort,
    current_app,
    redirect,
    render_template,
    request,
    url_for,
)

from mountains.context import current_user, db_conn
from mountains.discord import DiscordAPI
from mountains.errors import MountainException
from mountains.members import MemberCategory
from mountains.models.activity import Activity, activity_repo
from mountains.models.events import (
    Attendee,
    Event,
    EventType,
    attendees_repo,
    events_repo,
)
from mountains.models.pages import latest_content, latest_page, pages_repo
from mountains.models.tokens import ICSToken, tokens_ics_repo
from mountains.models.users import User, users_repo
from mountains.payments import EventPaymentMetadata, StripeAPI
from mountains.utils import now_utc, req_method, str_to_bool

logger = logging.getLogger(__name__)

blueprint = Blueprint("events", __name__, template_folder="templates")


@dataclass(kw_only=True)
class UserWithEventMetadata:
    user: User
    num_events: int
    attended_event_types: set[EventType]


@blueprint.route("/upcoming/")
@blueprint.route("/")
@blueprint.route("/<int:event_id>/")
def events(event_id: int | None = None):
    search = request.args.get("search")
    limit = request.args.get("limit", type=int, default=5)

    filters_enabled = "filters_enabled" in request.args

    if filters_enabled:
        event_types = request.args.getlist(
            "event_type", type=lambda x: EventType(int(x))
        )
    else:
        event_types = [t for t in EventType]

    if event_id is not None:
        # Single event display
        with db_conn() as conn:
            event = events_repo(conn).get_or_404(id=event_id)
            event_attendees, event_members = _events_attendees(conn, [event])

        if request.headers.get("HX-Target") == event.slug:
            return render_template(
                "events/_event.html.j2",
                event=event,
                attendees=event_attendees[event.id],
                members=event_members,
            )
        else:
            return render_template(
                "events/event.html.j2",
                event=event,
                attendees=event_attendees[event.id],
                members=event_members,
            )
    else:
        with db_conn() as conn:
            # Fetch all events initially
            events = _get_sorted_filtered_events(
                conn,
                event_types=event_types,
                search=search,
            )
            # Now, filter the events before calculating attendees to save ourselves some time!
            if request.headers.get("HX-Target") == "show-more-events":
                # Infinite scroll
                after_id = int(request.args["after"])
                after_ix = [e.id for e in events].index(after_id)
                events = events[after_ix + 1 :]
                template = "events/_event.list.html.j2"
            else:
                template = "events/events.html.j2"

            # And ensure we only pass a minimal set of events into events_attendees, as this is slow
            events = events[:limit]
            event_attendees, event_members = _events_attendees(conn, events)
        return render_template(
            template,
            events=events,
            event_type_set=EventType,
            event_attendees=event_attendees,
            members=event_members,
            search=search,
            event_types=event_types,
            filters_enabled=filters_enabled,
            limit=limit,
        )


@blueprint.route("/<id>/", methods=["POST"])
def event(id: int):
    if request.form["method"] == "DELETE":
        current_user.check_authorised()

        with db_conn() as conn:
            events_db = events_repo(conn)
            event = events_db.get_or_404(id=id)
            logger.info("Soft deleting event %s", event)
            events_repo(conn).update(id=id, is_deleted=True)
            activity_repo(conn).insert(
                Activity(
                    user_id=current_user.id,
                    event_id=event.id,
                    action="deleted event",
                )
            )

    # TODO: Message / noti
    return redirect(url_for(".events"))


@blueprint.route("/calendar/")
@blueprint.route("/calendar/<int:year>/<int:month>/")
def events_calendar(year: int | None = None, month: int | None = None):
    now = now_utc()
    if year is None:
        year = now.year
    if month is None:
        month = now.month

    # Get the first monday before start of month
    start = datetime.datetime(year, month, 1)
    start -= datetime.timedelta(days=start.weekday())

    # Get the last sunday after end of month
    ## Get the month-end
    if month == 12:
        end = datetime.datetime(year + 1, 1, 1)
    else:
        end = datetime.datetime(year, month + 1, 1)
    end -= datetime.timedelta(days=1)
    ## Push forward to next sunday, including the day itself (so technically next monday)
    end += datetime.timedelta(days=7 - end.weekday())

    # Get all events between both days
    with db_conn() as conn:
        # TODO: Use WHERE in DB
        events = [
            e
            for e in events_repo(conn).list_where(is_deleted=False)
            if (
                (e.event_dt >= start and e.event_dt <= end)
                or (
                    e.event_end_dt is not None
                    and e.event_end_dt >= start
                    and e.event_end_dt <= end
                )
            )
            and (current_user.is_site_admin or not e.is_draft)
        ]

    days = [
        start.date() + datetime.timedelta(days=i) for i in range((end - start).days)
    ]

    # These just need to be accurate down to year-month
    month_dt = datetime.datetime(year, month, 1)
    prev_month_dt = month_dt - datetime.timedelta(days=1)
    next_month_dt = month_dt + datetime.timedelta(days=40)

    return render_template(
        "events/calendar.html.j2",
        month_dt=month_dt,
        prev_month_dt=prev_month_dt,
        next_month_dt=next_month_dt,
        days=days,
        today=now,
        events=events,
    )


@blueprint.route("/add/", methods=["GET", "POST"])
@blueprint.route("/<int:id>/edit/", methods=["GET", "POST", "PUT"])
def edit_event(id: int | None = None):
    current_user.check_authorised()
    method = req_method(request)

    if id is not None:
        with db_conn() as conn:
            event = events_repo(conn).get(id=id)
        if event is None:
            abort(404)
    else:
        event = None

    error: str | None = None
    if method != "GET":
        try:
            with db_conn(locked=True) as conn:
                events_db = events_repo(conn)
                static_path = Path(current_app.config["STATIC_FOLDER"])
                if method == "POST" and event is None:
                    event = Event.from_form(
                        id=events_db.next_id(),
                        form=request.form,
                        files=request.files,
                        static_path=static_path,
                    )
                    events_db.insert(event)
                    action = "created event"
                elif method == "PUT" and event is not None:
                    assert event is not None
                    event = Event.from_form(
                        id=event.id,
                        form=request.form,
                        files=request.files,
                        created_on_utc=event.created_on_utc,
                        is_deleted=event.is_deleted,
                        static_path=static_path,
                    )
                    events_db.delete_where(id=event.id)
                    events_db.insert(event)
                    action = "edited event"
                else:
                    abort(405)
                activity_repo(conn).insert(
                    Activity(user_id=current_user.id, event_id=event.id, action=action)
                )

            return redirect(url_for(".event", id=event.id))
        except MountainException as e:
            error = str(e)

        return render_template(
            "events/event.edit.html.j2",
            editing=event,
            form=request.form,
            event_types=EventType,
            error=error,
        )
    else:
        event_form = {}

        # For default, use a copy if passed as ?copy_from and the ID is found...
        if event is None and (copy_id := request.args.get("copy_from", type=int)):
            with db_conn() as conn:
                copy_event = events_repo(conn).get(id=copy_id)

            if copy_event is not None:
                event_form = copy_event.to_form()
                # Manually remove the price_id to avoid charging for different events
                event_form["price_id"] = ""
            else:
                error = "Event not found for attempted copy, using default values..."
                logger.error("Attempt to copy with a missing event ID %s", copy_id)

        # Or use the old event if editing...
        if event is not None and not event_form:
            event_form = event.to_form()

        # If still nothing, and we were passed a template, use that
        if (
            event is None
            and not event_form
            and (template := request.args.get("template", type=int))
        ):
            template_names = {
                EventType.SUMMER_DAY_WALK: "template-summer-day-walk",
                EventType.SUMMER_WEEKEND: "template-summer-weekend",
                EventType.WINTER_DAY_WALK: "template-winter-day-walk",
                EventType.WINTER_WEEKEND: "template-winter-weekend",
                EventType.INDOOR_CLIMBING: "template-indoor-climbing",
                EventType.OUTDOOR_CLIMBING: "template-outdoor-climbing",
                EventType.RUNNING: "template-running",
                EventType.SOCIAL: "template-social",
            }
            event_type = EventType(template)
            event_form["event_type"] = str(event_type.value)
            if event_type in template_names:
                with db_conn() as conn:
                    event_form["description"] = latest_page(
                        template_names[event_type], pages_repo(conn)
                    ).markdown

            if event_type not in (EventType.SOCIAL,):
                event_form["show_participation_ice"] = "true"

            if event_type in (
                EventType.SUMMER_WEEKEND,
                EventType.WINTER_WEEKEND,
                EventType.OUTDOOR_CLIMBING,
            ):
                event_form["is_members_only"] = "true"

        return render_template(
            "events/event.edit.html.j2",
            editing=event,
            form=event_form,
            event_types=EventType,
            error=error,
        )


@blueprint.route("/<int:event_id>/addattendee/")
def event_attendee_add(event_id: int):
    with db_conn() as conn:
        if not current_user.is_authorised():
            abort(403)
        event = events_repo(conn).get_or_404(id=event_id)
        current_attending = set(
            a.user_id for a in attendees_repo(conn).list_where(event_id=event.id)
        )
        users = users_repo(conn).list()

    search = request.args.get("search", None)
    if search:
        users = [
            u
            for u in users
            if search.lower() in u.full_name.lower() and u.id not in current_attending
        ]
    else:
        users = []

    if request.headers.get("HX-Request"):
        return render_template(
            "events/admin._addattend.html.j2",
            event=event,
            users=users,
        )
    else:
        return render_template(
            "events/admin.addattend.html.j2",
            event=event,
            users=users,
        )


@blueprint.route("/<int:event_id>/pay/", methods=["GET", "POST"])
def pay_event(event_id: int):
    with db_conn() as conn:
        attendee = attendees_repo(conn).get_or_404(
            user_id=current_user.id, event_id=event_id
        )
        event = events_repo(conn).get_or_404(id=event_id)

    if not event.price_id:
        # TODO: Flash message
        return redirect(url_for(".event", id=event.id))
    elif attendee.is_trip_paid or attendee.is_waiting_list:
        # TODO: Flash message
        return redirect(url_for(".event", id=event.id))

    if request.method == "POST":
        stripe_api = StripeAPI.from_app(current_app)
        metadata = EventPaymentMetadata(user_id=current_user.id, event_id=event_id)
        checkout_url = stripe_api.create_checkout(
            event.price_id,
            success_url=url_for(
                ".event", id=event.id, pay_success=True, _external=True
            ),
            cancel_url=url_for(".event", id=event.id, pay_cancel=True, _external=True),
            metadata=metadata,
        )

        return redirect(checkout_url)
    else:
        notify_signup = "notify_signup" in request.args
        if request.headers.get("HX-Target") == event.slug:
            return render_template(
                "events/_pay.html.j2", event=event, notify_signup=notify_signup
            )
        else:
            return render_template(
                "events/pay.html.j2", event=event, notify_signup=notify_signup
            )


@blueprint.route("/<int:event_id>/attend/")
def attend_event(event_id: int):
    pages = {
        "discord": "discord-popup",
        "members_only": "members-only-popup",
        "ice": "ice-popup",
        "statement": "participation-statement",
        "trial": "trial-popup",
        "nonmember": "nonmember-popup",
    }

    with db_conn() as conn:
        event = events_repo(conn).get_or_404(id=event_id)

        # .finished_trial is set dynamically, once, and this is the place.
        # So we need to check it for all users that try and attend something
        past_events = None
        if not current_user.finished_trial:
            # Either they haven't finished, or it hasn't been updated
            attending = attendees_repo(conn).list_where(
                user_id=current_user.id, is_waiting_list=False
            )
            past_events = [
                e
                for e in events_repo(conn).get_all(
                    id=set(a.event_id for a in attending)
                )
                if not e.is_upcoming() and e.is_part_of_trial()
            ]
            if len(past_events) > current_app.config["CMC_MAX_TRIAL_EVENTS"]:
                logger.info(
                    f"Setting user {current_user.full_name} ({current_user.id}) to finished trial..."
                )
                users_repo(conn).update(id=current_user.id, finished_trial=True)

        new_current_user = users_repo(conn).get_or_404(id=current_user.id)
        match new_current_user.member_category():
            case MemberCategory.LAPSED:
                # Lapsed members get the end-of-trial popup
                popup_names = ["trial"]
            case MemberCategory.NONMEMBER:
                popup_names = ["nonmember"]
            case MemberCategory.MEMBER | MemberCategory.TRIAL:
                # We use the classic popups here
                popup_names = event.popups_for(current_user)

        popups = {name: latest_content(conn, pages[name]) for name in popup_names}

    if request.headers.get("HX-Target") == event.slug:
        return render_template(
            "events/_attend.html.j2",
            event=event,
            popups=popups,
            user=new_current_user,
        )
    else:
        return render_template(
            "events/attend.html.j2",
            event=event,
            popups=popups,
            user=new_current_user,
        )


@blueprint.route(
    "/<int:event_id>/attendees/<int:user_id>/",
    methods=["POST", "PUT", "DELETE"],
)
def attendee(event_id: int, user_id: int):
    current_user.check_authorised(user_id)
    method = req_method(request)

    # Handle updating ICE and mobile if provided
    if method == "POST":
        if "in_case_emergency" in request.form and "mobile" in request.form:
            with db_conn() as conn:
                users_repo(conn).update(
                    id=user_id,
                    in_case_emergency=request.form["in_case_emergency"],
                    mobile=request.form["mobile"],
                )

    with db_conn() as conn:
        event = events_repo(conn).get_or_404(id=event_id)
        user = users_repo(conn).get_or_404(id=user_id)

    if method == "POST":
        if event.is_open() or current_user.is_site_admin:
            attendee = _add_user_to_event(event, user.id)
            if attendee is None:
                # TODO: Message
                return redirect(url_for(".events", event_id=event.id))

            if (
                user.id == current_user.id
                and event.needs_payment_from(attendee)
                and not event.in_lottery_draw()
            ):
                # They need to pay - redirect straightaway
                return redirect(
                    url_for(".pay_event", event_id=event.id, notify_signup=True)
                )
            else:
                return redirect(url_for(".events", event_id=event.id))
        else:
            logger.error("User %s tried to add %s to closed event!", current_user, user)
            # TODO: Message
            return redirect(url_for(".events", event_id=event.id))
    elif method == "PUT":
        with db_conn() as conn:
            attendees_db = attendees_repo(conn)
            attendees_db.get_or_404(event_id=event.id, user_id=user_id)
            if "is_waiting_list" in request.form:
                is_waiting_list = str_to_bool(request.form["is_waiting_list"])
                attendees_db.update(
                    _where=dict(event_id=event.id, user_id=user_id),
                    is_waiting_list=is_waiting_list,
                )

                if is_waiting_list:
                    action = (
                        f"was moved by {current_user.full_name} to waiting list for"
                    )
                else:
                    action = f"was moved by {current_user.full_name} to attending for"
                activity_repo(conn).insert(
                    Activity(
                        user_id=user_id,
                        event_id=event_id,
                        action=action,
                    )
                )
            elif "is_trip_paid" in request.form:
                attendees_db.update(
                    _where=dict(event_id=event.id, user_id=user_id),
                    is_trip_paid=str_to_bool(request.form["is_trip_paid"]),
                )

        return redirect(url_for(".events", event_id=event.id))
    elif method == "DELETE":
        with db_conn() as conn:
            attendees_db = attendees_repo(conn)
            attendees_db.get_or_404(event_id=event.id, user_id=user_id)
            attendees_db.delete_where(event_id=event.id, user_id=user_id)
            if current_user.id != user_id:
                action = f"removed {user.full_name} from"
            else:
                action = "left"
            activity_repo(conn).insert(
                Activity(
                    user_id=current_user.id,
                    event_id=event_id,
                    action=action,
                )
            )

        return redirect(url_for(".events", event_id=event.id))
    else:
        abort(405)


@blueprint.route("/<int:event_id>/discordnames/")
def discord_names(event_id: int):
    with db_conn() as conn:
        event = events_repo(conn).get_or_404(id=event_id)
        attendees = attendees_repo(conn).list_where(
            event_id=event_id, is_waiting_list=False
        )
        users = users_repo(conn).get_all(id=set(a.user_id for a in attendees))

    discord = DiscordAPI.from_app(current_app)
    id_to_username = {m.id: m.username for m in discord.fetch_all_members()}

    if request.headers.get("HX-Request"):
        return render_template(
            "events/event._discordnames.html.j2",
            id_to_username=id_to_username,
            users=users,
            event=event,
        )
    else:
        return render_template(
            "events/event.discordnames.html.j2",
            id_to_username=id_to_username,
            users=users,
            event=event,
        )


@blueprint.route("/subscribe/")
def subscribe_calendar():
    with db_conn(locked=True) as conn:
        tokens_ics_db = tokens_ics_repo(conn)
        ics_token = tokens_ics_db.get(user_id=current_user.id)
        if not ics_token:
            ics_token = ICSToken.from_id(current_user.id)
            tokens_ics_db.insert(ics_token)
        token = ics_token.id
    all_ics_url = url_for("ics.calendar", _external=True, token=token)
    user_ics_url = url_for("ics.user_calendar", _external=True, token=token)

    # Webcal only supports https, so we replace the protocol here only if present
    all_webcal_url = all_ics_url.replace("https://", "webcal://", 1)
    user_webcal_url = user_ics_url.replace("https://", "webcal://", 1)
    return render_template(
        "events/subscribe.html.j2",
        all_ics_url=all_ics_url,
        user_ics_url=user_ics_url,
        all_webcal_url=all_webcal_url,
        user_webcal_url=user_webcal_url,
    )


@dataclass(slots=True)
class _CeilidhAttendee:
    user: User
    paid_deposit: bool
    added_to_only_event: bool
    paid_ceilidh_only: bool
    added_to_meal_event: bool
    paid_ceilidh_and_meal: bool

    def needs_updating(self) -> bool:
        return self.paid_deposit and not (
            self.added_to_meal_event and self.added_to_only_event
        )


@blueprint.route("/ceilidh-2026/", methods=["GET", "POST"])
def ceilidh_2026():
    """
    Special route for 2026 ceilidh - can be removed afterwards
    """
    # Hardcoded event IDs
    ceilidh_event_id = 868
    ceilidh_only_final_id = 882
    ceilidh_and_meal_final_id = 883
    with db_conn() as conn:
        attendees_db = attendees_repo(conn)
        events_db = events_repo(conn)
        ceilidh_attendees = attendees_db.list_where(
            event_id=ceilidh_event_id, is_waiting_list=False
        )
        only_final_map = {
            a.user_id: a
            for a in attendees_db.list_where(event_id=ceilidh_only_final_id)
        }
        meal_final_map = {
            a.user_id: a
            for a in attendees_db.list_where(event_id=ceilidh_and_meal_final_id)
        }
        user_map = {user.id: user for user in users_repo(conn).list()}
        ev_ceilidh_only_final = events_db.get_or_404(id=ceilidh_only_final_id)
        ev_ceilidh_meal_final = events_db.get_or_404(id=ceilidh_and_meal_final_id)

    ceilidh_atts: list[_CeilidhAttendee] = []
    for att in ceilidh_attendees:
        ceilidh_atts.append(
            _CeilidhAttendee(
                user=user_map[att.user_id],
                paid_deposit=att.is_trip_paid,
                added_to_only_event=att.user_id in only_final_map,
                paid_ceilidh_only=only_final_map[att.user_id].is_trip_paid
                if att.user_id in only_final_map
                else False,
                added_to_meal_event=att.user_id in meal_final_map,
                paid_ceilidh_and_meal=meal_final_map[att.user_id].is_trip_paid
                if att.user_id in meal_final_map
                else False,
            )
        )

    if request.method == "POST":
        if request.form["req_type"] == "admin_refresh":
            current_user.check_authorised()
            for attendee in ceilidh_atts:
                if attendee.paid_deposit:
                    if not attendee.added_to_only_event:
                        logger.info(
                            f"Adding {attendee.user.full_name} to ceilidh-only event..."
                        )
                        _add_user_to_event(ev_ceilidh_only_final, attendee.user.id)
                    if not attendee.added_to_meal_event:
                        logger.info(
                            f"Adding {attendee.user.full_name} to ceilidh+meal event..."
                        )
                        _add_user_to_event(ev_ceilidh_meal_final, attendee.user.id)
        elif request.form["req_type"] == "buy_meal":
            logger.info(f"Ceilidh meal purchase started by {current_user.full_name}...")
            stripe_api = StripeAPI.from_app(current_app)
            metadata = EventPaymentMetadata(
                user_id=current_user.id, event_id=ceilidh_and_meal_final_id
            )
            if ev_ceilidh_meal_final.price_id is None:
                abort(500)

            form_url = "https://docs.google.com/forms/d/e/1FAIpQLSeqe--u17_fvXk75ZvnoFb2cbyuqGkev34Tmlktd2nV1RWelg/viewform"
            checkout_url = stripe_api.create_checkout(
                ev_ceilidh_meal_final.price_id,
                # Redirect users to the meal selection form after payment
                success_url=form_url,
                cancel_url=url_for(".ceilidh_2026", _external=True),
                metadata=metadata,
            )

            return redirect(checkout_url)
        elif request.form["req_type"] == "buy_ceilidh":
            logger.info(f"Ceilidh only purchase started by {current_user.full_name}...")
            stripe_api = StripeAPI.from_app(current_app)
            metadata = EventPaymentMetadata(
                user_id=current_user.id, event_id=ceilidh_only_final_id
            )
            if ev_ceilidh_only_final.price_id is None:
                abort(500)
            checkout_url = stripe_api.create_checkout(
                ev_ceilidh_only_final.price_id,
                success_url=url_for(".ceilidh_2026", _external=True),
                cancel_url=url_for(".ceilidh_2026", _external=True),
                metadata=metadata,
            )

            return redirect(checkout_url)

        return redirect(url_for(".ceilidh_2026"))

    return render_template(
        "events/ceilidh.html.j2",
        attendees=ceilidh_atts,
        needs_updating=any(a.needs_updating() for a in ceilidh_atts),
        ceilidh_only_final_id=ceilidh_only_final_id,
        ceilidh_and_meal_final_id=ceilidh_and_meal_final_id,
    )


def _get_sorted_filtered_events(
    conn,
    event_types: list[EventType],
    search: str | None,
) -> list[Event]:
    events = [
        e
        for e in events_repo(conn).list_where(is_deleted=False)
        if e.event_type in event_types
    ]

    if not current_user.is_site_admin:
        events = [e for e in events if not e.is_draft]

    if search:
        events = [e for e in events if search.lower() in e.title.lower()]

    # Sort all future events in ascending, then all past in descending
    today = now_utc().date()
    events = sorted(
        [e for e in events if e.is_upcoming_on(today)],
        key=lambda e: e.event_dt,
    ) + sorted(
        [e for e in events if not e.is_upcoming_on(today)],
        reverse=True,
        key=lambda e: e.event_dt,
    )

    return events


def _events_attendees(
    conn: Connection, events: list[Event]
) -> tuple[dict[int, list[Attendee]], dict[int, UserWithEventMetadata]]:
    attendees_db = attendees_repo(conn)
    users_db = users_repo(conn)
    events_db = events_repo(conn)
    event_map = {e.id: e for e in events_db.list()}
    event_attendees: dict[int, list[Attendee]] = {}
    event_members: dict[int, UserWithEventMetadata] = {}
    for event in events:
        evt_attendees = attendees_db.list_where(event_id=event.id)
        for att_user in evt_attendees:
            if att_user.user_id not in event_members:
                # First time seeing this user, fetch the user details
                user = users_db.get(id=att_user.user_id)

                if user is not None:
                    # Compute the event-related statistics
                    attended_events = [
                        event_map[au.event_id]
                        for au in attendees_db.list_where(user_id=user.id)
                    ]
                    attended_events = [
                        e for e in attended_events if not e.is_upcoming()
                    ]
                    event_members[user.id] = UserWithEventMetadata(
                        user=user,
                        num_events=len([e for e in attended_events]),
                        attended_event_types=set(e.event_type for e in attended_events),
                    )

                else:
                    logger.warning(
                        "Event %s has unknown user id %s", event, att_user.user_id
                    )

        event_attendees[event.id] = evt_attendees

    return event_attendees, event_members


def _add_user_to_event(event: Event, user_id: int) -> None | Attendee:
    # Lock here as we need to check the waiting list
    with db_conn(locked=True) as conn:
        attendees_db = attendees_repo(conn)
        event_attendees = attendees_db.list_where(event_id=event.id)
        if user_id in [a.user_id for a in event_attendees]:
            logger.warning(
                "Attempt to add already existing user %s to event %s, ignoring...",
                user_id,
                event.slug,
            )
            return None
        else:
            attendee = Attendee(
                user_id=user_id,
                event_id=event.id,
                is_waiting_list=event.is_full(event_attendees),
            )

            attendees_db.insert(attendee)

            # Now log the event
            if current_user.id == user_id:
                if (
                    event.signup_open_dt is not None
                    and event.max_attendees is not None
                    and event.in_lottery_draw()
                ):
                    # This attendee was in the lottery, so we might need to resort attendees
                    new_attendees = attendees_db.list_where(event_id=event.id)

                    # Sort by
                    # - prior to start of signup, by time
                    # - in lottery period, by ticket
                    prior_to_start = sorted(
                        [
                            a
                            for a in new_attendees
                            if a.joined_at_gmt() < event.signup_open_dt
                        ],
                        key=lambda a: a.joined_at_utc,
                    )

                    post_start = sorted(
                        [
                            a
                            for a in new_attendees
                            if a.joined_at_gmt() >= event.signup_open_dt
                        ],
                        key=lambda a: a.lottery_draw,
                        reverse=True,  # highest draw wins
                    )
                    new_attendees = prior_to_start + post_start
                    for i, att in enumerate(new_attendees):
                        attendees_db.update(
                            _where={"user_id": att.user_id, "event_id": att.event_id},
                            is_waiting_list=i >= event.max_attendees,
                        )

                    action = f"joined lottery (drew: {attendee.lottery_draw}) for"
                else:
                    if attendee.is_waiting_list:
                        action = "joined waiting list for"
                    else:
                        action = "joined"
            else:
                if attendee.is_waiting_list:
                    action = (
                        f"was added by {current_user.full_name} to waiting list for"
                    )
                else:
                    action = f"was added by {current_user.full_name} to attending for"
            activity_repo(conn).insert(
                Activity(user_id=user_id, event_id=event.id, action=action)
            )
            return attendee
