from django import forms
from django.utils.translation import gettext_lazy as _

from apps.patients.models import Gender

from .models import OnlineSettings


class DetailsForm(forms.Form):
    """Who is booking (the booking page's last step before the code)."""

    visit_type = forms.IntegerField(widget=forms.HiddenInput)
    choice = forms.CharField(max_length=80, widget=forms.HiddenInput)
    name = forms.CharField(
        label=_("الاسم بالكامل"), min_length=5, max_length=150,
        widget=forms.TextInput(attrs={"autocomplete": "name", "dir": "auto"}),
    )  # fmt: skip
    phone = forms.CharField(
        label=_("رقم الموبايل (عليه واتساب)"), max_length=20,
        widget=forms.TextInput(attrs={"autocomplete": "tel", "inputmode": "tel", "dir": "ltr"}),
    )  # fmt: skip
    gender = forms.ChoiceField(label=_("النوع"), choices=Gender.choices, initial=Gender.FEMALE)
    reason = forms.CharField(label=_("سبب الزيارة (اختياري)"), required=False, max_length=150)
    consent = forms.BooleanField(
        label=_("موافق إن العيادة تبعتلي رسايل بالمواعيد على الواتساب"), required=False, initial=True
    )

    def clean_name(self):
        name = " ".join(self.cleaned_data["name"].split())
        if len(name.split()) < 2:
            raise forms.ValidationError(_("اكتب الاسم الأول واسم الأب على الأقل."))
        return name


class CodeForm(forms.Form):
    code_id = forms.IntegerField(widget=forms.HiddenInput)
    code = forms.CharField(
        label=_("الكود اللي وصلك على الواتساب"), max_length=12,
        widget=forms.TextInput(attrs={"inputmode": "numeric", "autocomplete": "one-time-code", "dir": "ltr"}),
    )  # fmt: skip


class OnlineSettingsForm(forms.ModelForm):
    class Meta:
        model = OnlineSettings
        fields = [
            "booking_enabled", "bot_enabled", "links_enabled", "days_ahead", "min_notice_hours", "change_min_hours",
            "link_days", "show_results", "intro",
        ]  # fmt: skip
