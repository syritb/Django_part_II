from django.urls import path

from . import views

app_name = "competitions"

c = "competitions/<int:pk>/"

urlpatterns = [
    path("dashboard/", views.dashboard, name="dashboard"),
    path("notifications/", views.notifications, name="notifications"),
    path("players/", views.all_players, name="all_players"),
    path("org/", views.org_admins, name="org_admins"),
    path("organizations/", views.org_list, name="org_list"),
    path("organizations/<int:org_id>/", views.org_detail, name="org_detail"),
    path("org/new/", views.org_create, name="org_create"),
    path("org/admins/<int:membership_id>/remove/", views.org_remove_admin, name="org_remove_admin"),

    path("join/", views.join, name="join"),
    path("join/<str:code>/", views.join_code, name="join_code"),

    path("competitions/new/", views.wizard, name="wizard"),
    path("competitions/new/<slug:step>/", views.wizard, name="wizard_step"),
    path("competitions/assistant/", views.assistant, name="assistant"),

    path(c, views.detail, name="detail"),
    path(c + "roster/<int:reg_id>/edit/", views.edit_player, name="edit_player"),
    path(c + "withdraw-me/", views.withdraw_me, name="withdraw_me"),
    path(c + "standings.json", views.standings_json, name="standings_json"),

    path(c + "roster/add/", views.add_player, name="add_player"),
    path(c + "roster/upload/", views.roster_upload, name="roster_upload"),
    path(c + "roster/template/", views.roster_template, name="roster_template"),
    path(c + "roster/<int:reg_id>/withdraw/", views.withdraw_player, name="withdraw_player"),
    path(c + "roster/<int:reg_id>/replace/", views.replace_player, name="replace_player"),
    path(c + "teams/add/", views.add_team, name="add_team"),
    path(c + "teams/auto/", views.auto_pair, name="auto_pair"),
    path(c + "teams/<int:team_id>/dissolve/", views.dissolve_team, name="dissolve_team"),
    path(c + "invites/add/", views.add_invite, name="add_invite"),
    path(c + "invites/qr/", views.invite_qr, name="invite_qr"),
    path(c + "invites/<int:inv_id>/revoke/", views.revoke_invite, name="revoke_invite"),

    path(c + "weeks/<int:session_id>/generate/", views.generate, name="generate"),
    path(c + "weeks/<int:session_id>/discard/", views.discard, name="discard"),
    path(c + "weeks/<int:session_id>/edit/", views.edit_session, name="edit_session"),
    path(c + "weeks/<int:session_id>/courts/<int:court_id>/toggle/", views.toggle_court, name="toggle_court"),
    path(c + "publish/", views.publish, name="publish"),
    path(c + "matches/<int:match_id>/edit/", views.edit_match, name="edit_match"),
    path(c + "matches/<int:match_id>/lock/", views.toggle_lock, name="toggle_lock"),
    path(c + "matches/<int:match_id>/score/", views.submit_score, name="submit_score"),
    path(c + "matches/<int:match_id>/void/", views.void_score, name="void_score"),
    path(c + "matches/<int:match_id>/start/", views.start_match, name="start_match"),

    path(c + "settings/", views.update_settings, name="update_settings"),
    path(c + "courts/add/", views.add_court, name="add_court"),
    path(c + "courts/<int:court_id>/toggle/", views.toggle_court_active, name="toggle_court_active"),
    path(c + "courts/assign/", views.assign_court_admin, name="assign_court_admin"),
    path(c + "state/<slug:action>/", views.change_state, name="change_state"),

    path("board/<slug:slug>/", views.board, name="board"),
    path("board/<slug:slug>/live.json", views.board_json, name="board_json"),
]
