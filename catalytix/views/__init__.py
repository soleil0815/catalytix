"""Helper functions for the views."""
from __future__ import annotations

from functools import wraps
from urllib.parse import urlsplit

from flask import abort, flash, g, request
from flask_login import current_user, login_required
from markupsafe import Markup, escape


def librarian_required(fn):
    @wraps(fn)
    @login_required
    def wrapper(*args, **kwargs):
        if not current_user.is_librarian:
            abort(403)
        return fn(*args, **kwargs)
    return wrapper


def admin_required(fn):
    @wraps(fn)
    @login_required
    def wrapper(*args, **kwargs):
        if not current_user.is_admin:
            abort(403)
        return fn(*args, **kwargs)
    return wrapper


def form_str(name: str, maxlen: int = 500) -> str:
    return (request.form.get(name) or "").strip()[:maxlen]


DB_INT_MAX = 2_147_483_647   # largest value an INTEGER column holds everywhere (including MySQL/PostgreSQL)


def is_digits(value) -> bool:
    """ASCII digits 0–9 only (str.isdigit() also accepts "²" or other scripts – int() fails on those)."""
    return isinstance(value, str) and value.isascii() and value.isdecimal()


def parse_int(value, maximum: int = DB_INT_MAX) -> int | None:
    """Integer from text (ASCII, optional minus sign) or int; otherwise None. Values too large → None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        val = value
    elif isinstance(value, str):
        value = value.strip()
        sign = -1 if value.startswith("-") else 1
        digits = value[1:] if value[:1] in "+-" else value
        if not is_digits(digits) or len(digits) > 18:
            return None
        val = sign * int(digits)
    else:
        return None
    return val if abs(val) <= maximum else None


def parse_id(value) -> int | None:
    """Database ID (positive, within INTEGER range) from form/URL text; otherwise None."""
    val = parse_int(value)
    return val if val is not None and val > 0 else None


def get_by_id(model, ident):
    """db.session.get with range check: huge IDs from URL/form → None (otherwise OverflowError → 500)."""
    from ..models import db
    if isinstance(ident, bool) or not isinstance(ident, int) or not 0 < ident <= DB_INT_MAX:
        return None
    return db.session.get(model, ident)


def form_int(name: str, default: int | None = None, minimum: int | None = None,
             maximum: int = DB_INT_MAX) -> int | None:
    raw = (request.form.get(name) or "").strip()
    digits = raw[1:] if raw[:1] in "+-" else raw
    if not is_digits(digits):
        return default
    val = int(raw) if len(digits) <= 18 else (maximum if raw[:1] != "-" else -maximum)
    if minimum is not None and val < minimum:
        return minimum
    return min(val, maximum)


def form_bool(name: str) -> bool:
    return request.form.get(name) in ("1", "on", "true", "yes")


def safe_next(target: str | None) -> str | None:
    """Allow only relative redirects (no open redirect)."""
    if not target or any(ord(ch) < 0x21 or ch == "\x7f" for ch in target):
        return None   # browsers strip tab/newline – "/\t/evil" would otherwise become "//evil"
    if not target.startswith("/") or target.startswith("//") or "\\" in target:
        return None
    parts = urlsplit(target)
    if parts.scheme or parts.netloc:      # explicit check (also what code scanners recognise as safe)
        return None
    return target


# ---------------------------------------------------------------- Errors shown at the form field
#
# A view that re-renders a form after a failed POST calls form_error(field, message): the message is shown as the
# usual toast (summary) and directly under the field. The template helpers below read the posted values back, so the
# person does not have to type everything again – for edit forms too, where the view rolls the object back.
#
#   <input id="f-name" name="name" value="{{ field_value('name', group.name) }}" {{ field_attrs('name', 'h-name') }}>
#   {{ field_error('name') }}
#
# form= (optional) names the form on pages with several forms: field_value() only returns posted values for the
# form that failed. Passwords are never echoed back.

def form_error(field: str, message: str, form: str | None = None) -> None:
    """Report a validation error for a field (toast + message under the field)."""
    errors = g.setdefault("form_errors", {})
    errors.setdefault(field, message)
    g.form_failed = form or ""
    flash(message, "error")


def form_failed(form: str | None = None) -> bool:
    """Has the current request rejected a posted form (optionally: this form)?"""
    failed = g.get("form_failed")
    return failed is not None and (form is None or failed == form)


def _field_id(field: str) -> str:
    return "err-" + "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in field)


def field_value(name: str, default=None, form: str | None = None):
    """Value for a form field: what was posted if the form failed, otherwise the stored value."""
    if form_failed(form) and request.method == "POST":
        return request.form.get(name, "")
    return "" if default is None else default


def field_checked(name: str, default: bool, value: str = "1", form: str | None = None) -> bool:
    """Checkbox state: as posted if the form failed, otherwise the stored state."""
    if form_failed(form) and request.method == "POST":
        return value in request.form.getlist(name)
    return bool(default)


def field_attrs(field: str, describedby: str = "") -> Markup:
    """aria-invalid/aria-describedby for an input with an error (plus the id of an existing hint); nothing
    otherwise, so the markup of a form without errors stays as it was."""
    if field not in g.get("form_errors", {}):
        return Markup("")
    ids = " ".join(i for i in (_field_id(field), describedby) if i)
    return Markup(f' aria-invalid="true" aria-describedby="{escape(ids)}"')


def field_error(field: str) -> Markup:
    """The error message under a field (empty if there is none)."""
    message = g.get("form_errors", {}).get(field)
    if not message:
        return Markup("")
    return Markup('<div class="field-error" id="{}">{}</div>').format(_field_id(field), message)


def register_form_helpers(app) -> None:
    app.jinja_env.globals.update(field_value=field_value, field_checked=field_checked, field_attrs=field_attrs,
                                 field_error=field_error, form_failed=form_failed)
