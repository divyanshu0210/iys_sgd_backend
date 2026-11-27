# yatra_registration/templatetags/admin_extras.py
from django import template
import re

register = template.Library()

@register.filter
def get_item(dictionary, key):
    return dictionary.get(key)


@register.filter
def compact_ticket_seat(value):
    """Hide a berth type after a coach and seat number, preserving other statuses."""
    value = value or ''
    match = re.match(r'^\s*((?:CNF\s*/\s*)?[^/]+\s*/\s*\d+)\s*/.*$', value, re.IGNORECASE)
    return match.group(1).strip() if match else value
