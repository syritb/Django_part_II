from django.contrib import messages
from django.contrib.auth import login
from django.contrib.auth import views as auth_views
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render
from django.utils.http import url_has_allowed_host_and_scheme

from . import ratelimit
from .forms import ProfileForm, SignInForm, SignUpForm
from .models import profile_for

LOGIN_LIMIT = 10          # attempts
LOGIN_WINDOW = 15 * 60    # per 15 minutes per IP


class SignInView(auth_views.LoginView):
    template_name = "registration/login.html"
    authentication_form = SignInForm
    redirect_authenticated_user = True

    def post(self, request, *args, **kwargs):
        if ratelimit.is_limited(request, "login", LOGIN_LIMIT):
            form = self.get_form()
            form.add_error(None, "Too many sign-in attempts. Please wait 15 minutes and try again.")
            return self.render_to_response(self.get_context_data(form=form), status=429)
        return super().post(request, *args, **kwargs)

    def form_invalid(self, form):
        ratelimit.hit(self.request, "login", LOGIN_LIMIT, LOGIN_WINDOW)
        return super().form_invalid(form)


def signup(request):
    if request.user.is_authenticated:
        return redirect("competitions:dashboard")
    next_url = request.GET.get("next") or request.POST.get("next") or ""
    if request.method == "POST":
        form = SignUpForm(request.POST)
        if form.is_valid():
            user = form.save()
            login(request, user)
            messages.success(request, "Welcome to CourtFlow! Your account is ready.")
            if next_url and url_has_allowed_host_and_scheme(next_url, {request.get_host()}):
                return redirect(next_url)
            return redirect("competitions:dashboard")
    else:
        form = SignUpForm()
    return render(request, "accounts/signup.html", {"form": form, "next": next_url})


@login_required
def profile(request):
    prof = profile_for(request.user)
    if request.method == "POST":
        form = ProfileForm(request.POST, instance=prof, user=request.user)
        if form.is_valid():
            form.save()
            messages.success(request, "Profile saved.")
            return redirect("accounts:profile")
    else:
        form = ProfileForm(instance=prof, user=request.user)
    return render(request, "accounts/profile.html", {"form": form})
