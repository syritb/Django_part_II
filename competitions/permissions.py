"""Server-side authorization. Every write view calls one of these."""
from functools import wraps

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404

from .models import Competition, Organization, OrganizationMembership, Registration


def admin_org_ids(user):
    if not user.is_authenticated:
        return []
    if user.is_superuser:
        return list(Organization.objects.values_list("id", flat=True))
    return list(OrganizationMembership.objects.filter(user=user).values_list("organization_id", flat=True))


def is_admin_user(user):
    return bool(admin_org_ids(user))


def is_comp_admin(user, competition):
    """Directors/co-admins of the competition's organization — or the site owner (superuser),
    who can open every organization's competitions from the Organizations page."""
    if not user.is_authenticated:
        return False
    return user.is_superuser or competition.organization_id in admin_org_ids(user)


def visible_orgs(user):
    """Organizations a user may browse: all of them for the site owner, otherwise their own."""
    if user.is_superuser:
        return Organization.objects.all()
    return Organization.objects.filter(memberships__user=user).distinct()

def player_registration(user, competition):
    if not user.is_authenticated:
        return None
    return Registration.objects.filter(competition=competition, user=user,
                                       status=Registration.Status.ACTIVE).first()


def can_submit_score(user, match):
    comp = match.competition
    if is_comp_admin(user, comp):
        return True
    if not comp.players_can_score:
        return False
    reg = player_registration(user, comp)
    return bool(reg) and match.participants.filter(registration=reg).exists()


def competition_admin_required(view):
    """Decorator: loads `competition` by pk and checks admin rights."""
    @login_required
    @wraps(view)
    def wrapper(request, pk, *args, **kwargs):
        comp = get_object_or_404(Competition.objects.select_related("organization"), pk=pk)
        if not is_comp_admin(request.user, comp):
            raise PermissionDenied("Only competition admins can do that.")
        return view(request, comp, *args, **kwargs)
    return wrapper
