from django.conf import settings
from django.db import models


class Gender(models.TextChoices):
    """Explicit eligibility field. Never inferred from a name."""
    MALE = "M", "Male"
    FEMALE = "F", "Female"


class Skill(models.TextChoices):
    BEGINNER = "beginner", "Beginner"
    INTERMEDIATE = "intermediate", "Intermediate"
    ADVANCED = "advanced", "Advanced"


class Profile(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
                                related_name="profile")
    display_name = models.CharField(max_length=80)
    gender = models.CharField(
        max_length=1, choices=Gender.choices, blank=True,
        help_text="Used only to check eligibility for gender and mixed divisions.")
    skill = models.CharField(max_length=20, choices=Skill.choices, default=Skill.BEGINNER)
    phone = models.CharField(max_length=30, blank=True,
                             help_text="Private. Visible to competition admins only.")

    def __str__(self):
        return self.display_name or self.user.get_username()


def profile_for(user):
    """Return the user's profile, creating it on first use."""
    profile, _ = Profile.objects.get_or_create(
        user=user,
        defaults={"display_name": user.get_full_name() or user.get_username()},
    )
    return profile
