from django.apps import AppConfig


class HubCalendarConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'hub_calendar'
    verbose_name = 'Calendar'

    def ready(self):
        from . import sharing

        sharing.publish_on_start()
