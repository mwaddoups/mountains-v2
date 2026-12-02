import datetime
import logging
from pathlib import Path

from flask import (
    Blueprint,
    Response,
    abort,
    current_app,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from mountains import albums, committee, events, kit, members
from mountains.context import current_user, db_conn, send_mail
from mountains.errors import MountainException
from mountains.models.pages import latest_content
from mountains.models.tokens import tokens_repo
from mountains.models.users import upload_profile, users_repo
from mountains.payments import MembershipPaymentMetadata, StripeAPI

logger = logging.getLogger(__name__)


def routes(blueprint: Blueprint):
    @blueprint.before_request
    def require_logon():
        logon_url_with_redirect = _hard_redirect(
            url_for("auth.login", redirect=request.path)
        )
        if (token_id := session.get("token_id")) is None:
            return logon_url_with_redirect
        else:
            with db_conn() as conn:
                token = tokens_repo(conn).get(id=token_id)
                if token is None:
                    # Something weird happened
                    del session["token_id"]
                    return logon_url_with_redirect

                user = users_repo(conn).get(id=token.user_id)
                if user is None:
                    # Something weird happened
                    del session["token_id"]
                    return logon_url_with_redirect
                elif (
                    user.is_dormant
                    and request.endpoint
                    and not request.endpoint.endswith("dormant")
                ):
                    # Needs to be absolute as wont necesarily be called from within this app
                    return _hard_redirect(url_for("platform.dormant"))

    @blueprint.route("/dormant/", methods=["GET", "POST"])
    def dormant():
        if request.method == "POST":
            with db_conn() as conn:
                users_repo(conn).update(id=current_user.id, is_dormant=False)
            return redirect(url_for(".home"))
        else:
            with db_conn() as conn:
                page = latest_content(conn, "dormant-return")
            return render_template("platform/dormant.html.j2", content=page)

    @blueprint.route("/")
    @blueprint.route("/info/")
    @blueprint.route("/info/<page>")
    def home(page: str | None = None):
        info_pages = {
            "day-walks": "info-day-walks",
            "hut-weekends": "info-hut-weekends",
            "climbing": "info-climbing",
            "running": "info-running",
            "club-policies": "info-club-policies",
            "club-minutes": "info-club-minutes",
        }
        if page is None:
            with db_conn() as conn:
                bullet_pages = {
                    c: latest_content(conn, f"bullet-{c}")
                    for c in (
                        "day-walks",
                        "hut-weekends",
                        "indoor-climbing",
                        "outdoor-climbing",
                        "running",
                        "winter",
                        "socials",
                    )
                }
            return render_template("platform/home.html.j2", bullet_pages=bullet_pages)
        elif page in info_pages:
            with db_conn() as conn:
                page_text = latest_content(conn, info_pages[page])
            return render_template("platform/info.page.html.j2", content=page_text)
        else:
            abort(404)

    @blueprint.route("/resources/")
    def resources():
        with db_conn() as conn:
            page_text = latest_content(conn, "club-resources")
        return render_template("platform/info.page.html.j2", content=page_text)

    @blueprint.route("/feedback/")
    def feedback():
        with db_conn() as conn:
            page_text = latest_content(conn, "feedback-and-complaints")
        return render_template("platform/info.page.html.j2", content=page_text)

    @blueprint.route("/join/", methods=["GET", "POST"])
    def join():
        with db_conn() as conn:
            page = latest_content(conn, "join-club")
        active_expiry = current_app.config["CMC_MEMBERSHIP_EXPIRY"]
        stripe_api = StripeAPI.from_app(current_app)
        if request.method == "POST":
            metadata = MembershipPaymentMetadata(
                user_id=current_user.id,
                membership_expiry=active_expiry,
                date_of_birth=request.form["date_of_birth"],
                address=request.form["address"],
                postcode=request.form["postcode"],
                mobile_number=request.form["mobile_number"],
                ms_number=request.form["ms_number"],
            )
            try:
                metadata.validate(request.form["existing_ms"])  # type: ignore - literal is fine
            except MountainException as e:
                logger.error(
                    f"Error validating join form with metadata {metadata}", exc_info=e
                )
                return redirect(url_for(".join", error=str(e)))

            checkout_url = stripe_api.create_checkout(
                request.form["price_id"],
                success_url=url_for(".join", _external=True, success=True),
                cancel_url=url_for(".join", _external=True, cancel=True),
                metadata=metadata,
            )

            return redirect(checkout_url)
        else:
            try:
                membership_prices = stripe_api.membership_options(active_expiry)
            except Exception:
                logger.exception("Error while fetching membership options from stripe!")
                membership_prices = []

            # Close membership for renewal if we have more than 1 month to go
            current_date = datetime.date.today()
            closed_for_renewals = current_date > active_expiry - datetime.timedelta(
                days=30
            )

            trial_application = (
                current_user.member_category() == events.MemberCategory.NONMEMBER
            )

            return render_template(
                "platform/joinclub.html.j2",
                join_page=page,
                join_success="success" in request.args,
                join_cancel="cancel" in request.args,
                error=request.args.get("error", None),
                trial_submitted=request.args.get("trial_submit", None),
                membership_expiry=active_expiry,
                membership_prices=membership_prices,
                closed_for_renewals=closed_for_renewals,
                trial_application=trial_application,
            )

    @blueprint.route("/join/trial-application", methods=["POST"])
    def trial_application():
        form = request.form

        # First, update their public profile
        with db_conn(locked=True) as conn:
            users_repo(conn).update(
                id=current_user.id,
                about=form["about"],
                in_case_emergency=form["in_case_emergency"],
                mobile=form["mobile"],
            )
            if "profile_picture" in request.files:
                pic = request.files["profile_picture"]
                if pic.filename:
                    profile_url = upload_profile(
                        file=request.files["profile_picture"],
                        static_dir=Path(current_app.config["STATIC_FOLDER"]),
                        user=current_user,
                    )
                    users_repo(conn).update(
                        id=current_user.id, profile_picture_url=profile_url
                    )

        # Then, build the private email
        send_mail(
            to=["committee@clydemc.org", current_user.email],
            subject=f"Trial Application Submitted ({current_user.full_name})!",
            msg_markdown="\n\n".join([
                "# New Trial Application",
                f"Application submitted for [{current_user.full_name}]({url_for('platform.members.member', slug=current_user.slug, _external=True)})",
                "Please see the new members details below.",
                "## Activities",
                "\n".join(
                    " - " + k[4:].replace("_", " ").capitalize()
                    for k in form
                    if k.startswith("exp_")
                ),
                "## Mountaineering Background",
                form["priv_background"],
                "## What are you hoping to get out of the club?",
                form["priv_club_hopes"],
                "## Anything else?",
                form["priv_anything_else"],
            ]),
        )

        return redirect(url_for(".join", trial_submit="1"))

    blueprint.register_blueprint(members.blueprint, url_prefix="/members")
    blueprint.register_blueprint(committee.blueprint, url_prefix="/committee")
    blueprint.register_blueprint(albums.blueprint, url_prefix="/albums")
    blueprint.register_blueprint(events.blueprint, url_prefix="/events")
    blueprint.register_blueprint(kit.blueprint, url_prefix="/kit")


def _hard_redirect(url):
    if request.headers.get("HX-Request"):
        response = Response(status=200)
        response.headers["HX-Redirect"] = url
        return response
    else:
        response = redirect(url)

    return response
