from horilla.scheduling import register_job
from horilla_integrations.delivery import deliver_due

register_job(deliver_due, "interval", seconds=30)
