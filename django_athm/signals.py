from django.dispatch import Signal

payment_completed = Signal()
payment_cancelled = Signal()
payment_expired = Signal()

refund_sent = Signal()
