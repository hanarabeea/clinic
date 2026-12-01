from django.contrib import messages
from django.http import Http404
from django.shortcuts import redirect, render
from django.utils.translation import gettext as _

from apps.accounts.permissions import require_perm
from apps.audit import services as audit

from . import services
from .models import RecallCampaign, RecallKind


@require_perm("recall.send")
def home(request):
    """Every recall list with how many are on it, and the campaigns sent so far."""
    org = request.organization
    lists = []
    for kind, label in services.kinds_for(org):
        people = services.candidates(org, kind)
        lists.append((kind, label, len(people), sum(1 for c in people if c.can_message)))
    campaigns = RecallCampaign.objects.for_org(org).select_related("created_by")[:20]
    return render(request, "recalls/home.html", {"lists": lists, "campaigns": campaigns})


@require_perm("recall.send")
def kind_view(request, kind):
    org = request.organization
    if kind not in dict(services.kinds_for(org)):
        raise Http404
    body = request.POST.get("body") if request.method == "POST" else services.DEFAULT_BODIES[kind]
    if request.method == "POST":
        try:
            campaign = services.send(org, kind, request.POST.getlist("patients"), body, by=request.user)
        except services.RecallError as e:
            messages.error(request, str(e))
        else:
            audit.log("recall.sent", request=request, target=campaign, summary=f"{kind}: {campaign.sent_count}")
            messages.success(request, _("اتجهزت %(n)s رسالة، هتتبعت واحدة ورا التانية.") % {"n": campaign.sent_count})
            return redirect("recalls:home")
    people = services.candidates(org, kind)
    return render(
        request,
        "recalls/kind.html",
        {"kind": kind, "label": RecallKind(kind).label, "people": people, "body": body,
         "max": services.MAX_PER_CAMPAIGN, "cooldown": services.COOLDOWN_DAYS},
    )  # fmt: skip
