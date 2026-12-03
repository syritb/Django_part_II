from django import forms
from django.contrib.auth.forms import AuthenticationForm, UserCreationForm
from django.contrib.auth.models import User

from .models import Gender, Profile, Skill


class SignInForm(AuthenticationForm):
    username = forms.CharField(widget=forms.TextInput(attrs={"autocomplete": "username", "autofocus": True}))


class SignUpForm(UserCreationForm):
    display_name = forms.CharField(max_length=80, label="Name shown on schedules")
    email = forms.EmailField(help_text="Private — only admins can see it.")
    gender = forms.ChoiceField(
        choices=[("", "Prefer not to say")] + list(Gender.choices), required=False,
        help_text="Needed only for gender and mixed-doubles divisions.")
    skill = forms.ChoiceField(choices=Skill.choices)

    class Meta(UserCreationForm.Meta):
        model = User
        fields = ("username", "email")

    def clean_email(self):
        email = self.cleaned_data["email"].lower()
        if User.objects.filter(email__iexact=email).exists():
            raise forms.ValidationError("An account with this email already exists.")
        return email

    def save(self, commit=True):
        user = super().save(commit=False)
        user.email = self.cleaned_data["email"]
        if commit:
            user.save()
            Profile.objects.update_or_create(user=user, defaults={
                "display_name": self.cleaned_data["display_name"],
                "gender": self.cleaned_data["gender"],
                "skill": self.cleaned_data["skill"],
            })
        return user


class ProfileForm(forms.ModelForm):
    # Email lives on the User (login account), not the Profile, so it's an extra field.
    email = forms.EmailField(help_text="Private — only competition admins can see it.")
    field_order = ["display_name", "email", "gender", "skill", "phone"]

    class Meta:
        model = Profile
        fields = ("display_name", "gender", "skill", "phone")
        widgets = {"phone": forms.TextInput(attrs={"autocomplete": "tel"})}

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user
        self.fields["email"].initial = user.email
        self.fields["email"].widget.attrs["autocomplete"] = "email"

    def clean_email(self):
        email = self.cleaned_data["email"].lower()
        if User.objects.filter(email__iexact=email).exclude(pk=self.user.pk).exists():
            raise forms.ValidationError("Another account already uses this email.")
        return email

    def save(self, commit=True):
        profile = super().save(commit)
        if commit and self.user.email != self.cleaned_data["email"]:
            self.user.email = self.cleaned_data["email"]
            self.user.save(update_fields=["email"])
        return profile