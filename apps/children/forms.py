from django import forms

from .models import ChildSettings, Vaccine


class ChildSettingsForm(forms.ModelForm):
    class Meta:
        model = ChildSettings
        fields = ["reminders_enabled", "remind_days_before", "follow_until_years"]


class VaccineForm(forms.ModelForm):
    class Meta:
        model = Vaccine
        fields = ["name", "dose", "due_months", "grace_days", "protects", "amount", "route", "compulsory", "order"]
