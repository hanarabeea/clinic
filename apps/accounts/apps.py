from django.apps import AppConfig


class AccountsConfig(AppConfig):
    name = "apps.accounts"
    label = "accounts"
    verbose_name = "الحسابات"

    def ready(self):
        from . import twofactor

        twofactor.connect()
