"""Two-step sign-in screens: your own set-up page, the code page after the password, and switching it off for an
employee who lost their phone (user.manage)."""

from django.contrib import messages
from django.contrib.auth import logout
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from apps.audit import services as audit

from . import twofactor
from .permissions import require_perm


def _next(request) -> str:
    target = request.POST.get("next") or request.GET.get("next") or "/"
    hosts = {request.get_host()}
    safe = url_has_allowed_host_and_scheme(target, allowed_hosts=hosts, require_https=request.is_secure())
    if not safe:
        return "/"
    return target


def _verified(request):
    request.session[twofactor.SESSION_KEY] = True
    request.session[twofactor.STATE_KEY] = "on"


@login_required
def setup(request):
    """Turn it on (a key for the app, then the first code), see how many recovery codes are left, get new ones, or
    turn it off (password + a code; not when the role requires it)."""
    user = request.user
    tf = twofactor.state(user)
    required = twofactor.required(getattr(request, "membership", None))
    ctx = {"tf": tf, "required": required, "next": _next(request)}
    action = request.POST.get("action") if request.method == "POST" else ""

    if action == "begin":
        tf = twofactor.begin(user)
    elif action == "confirm":
        codes = twofactor.confirm(user, request.POST.get("code", ""))
        if codes is None:
            messages.error(request, _("الكود غلط. اتأكد إن ساعة الموبايل مظبوطة واكتب الكود اللي ظاهر دلوقتي."))
            tf = twofactor.state(user)
        else:
            _verified(request)
            audit.log("user.two_factor_on", request=request, target=user)
            ctx["recovery_codes"] = codes
            tf = twofactor.state(user)
    elif action == "codes" and tf and tf.is_on:
        if twofactor.check(user, request.POST.get("code", "")):
            ctx["recovery_codes"] = twofactor.new_recovery_codes(user)
            audit.log("user.two_factor_codes", request=request, target=user)
        else:
            messages.error(request, _("الكود غلط."))
    elif action == "off" and tf and tf.is_on:
        if required:
            messages.error(request, _("دورك في العيادة لازم يكون عليه التحقق بخطوتين."))
        elif not user.check_password(request.POST.get("password", "")) or not twofactor.check(
            user, request.POST.get("code", "")
        ):
            messages.error(request, _("كلمة السر أو الكود غلط."))
        else:
            twofactor.turn_off(user)
            request.session[twofactor.STATE_KEY] = "off"
            audit.log("user.two_factor_off", request=request, target=user)
            messages.success(request, _("التحقق بخطوتين اتقفل."))
            return redirect("accounts:two_factor")

    tf = twofactor.state(user)
    if tf and not tf.is_on:
        secret = twofactor.secret_of(tf)
        account = user.username or user.email or str(user.pk)
        issuer = getattr(getattr(request, "organization", None), "name_ar", "") or "DigiClinic"
        ctx.update({"key": twofactor.grouped(secret), "uri": twofactor.setup_uri(secret, account, issuer)})
    ctx["tf"] = tf
    ctx["codes_left"] = len(tf.recovery_hashes) if tf and tf.is_on else 0
    return render(request, "accounts/two_factor.html", ctx)


def verify(request):
    """The code page after the password."""
    user = request.user
    if not user.is_authenticated:
        return redirect("accounts:login")
    if request.session.get(twofactor.SESSION_KEY) or not twofactor.is_on(user):
        return redirect(_next(request))
    if request.method == "POST":
        how = twofactor.check(user, request.POST.get("code", ""))
        if how:
            twofactor.clear_wrong(user)
            _verified(request)
            audit.log("user.two_factor_verified", request=request, target=user, summary=how)
            if how == "recovery":
                left = len(twofactor.state(user).recovery_hashes)
                messages.warning(request, _("استخدمت كود احتياطي. فاضل %(n)s.") % {"n": left})
            return redirect(_next(request))
        if twofactor.count_wrong(user) >= twofactor.MAX_TRIES:
            audit.log("user.two_factor_locked", request=request, target=user)
            logout(request)
            messages.error(request, _("أكواد غلط كتير. ادخل تاني بعد شوية."))
            return redirect("accounts:login")
        messages.error(request, _("الكود غلط."))
    return render(request, "accounts/two_factor_verify.html", {"next": _next(request)})


@require_POST
@require_perm("user.manage")
def member_off(request, pk):
    """An employee lost their phone and their recovery codes: switch it off so they can sign in and set it up again."""
    from .views import _editable_membership

    m = _editable_membership(request, pk)
    if twofactor.turn_off(m.user):
        audit.log("user.two_factor_reset", request=request, target=m.user)
        messages.success(request, _("التحقق بخطوتين اتقفل لـ%(n)s. هيظبطه تاني أول ما يدخل.") % {"n": m.user.username})
    return redirect("accounts:member_edit", pk=m.pk)
