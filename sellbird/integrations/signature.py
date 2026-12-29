"""A sender card (photo, full name, links) and/or a logo under every
email the native providers send.

Off by default: email goes out as plain text. With
``channels.email.signature.logo`` set, Gmail, Microsoft 365 and SMTP send
each email as HTML, with the logo embedded in the message itself (an inline
``cid:`` image), so it shows without the recipient allowing remote images.
Gmail and SMTP also carry the same plain text as the HTML's alternative.

The words are the ones Orqad Reach wrote, unchanged: the HTML is that text,
escaped, with its paragraphs and line breaks kept and its web addresses made
clickable. The pre-send gate checks that text, so the only link the HTML adds
is the logo's own ``link``, which you set.

A logo that's missing, too big or not an image never lets an email go out
without it: the sender holds the outbox (``signature_problem``) and the
providers refuse to send (``SignatureError``).
"""

import hashlib
import html
import re
from dataclasses import dataclass
from email.message import EmailMessage
from pathlib import Path

from sellbird.paths import PROJECT_ROOT

# Bigger images hurt deliverability, and a logo never needs more.
MAX_LOGO_BYTES = 100_000
MAX_LOGO_PIXELS = 20_000

_URL = re.compile(r"https?://[!#-;=?-~]+")   # printable ASCII except space, " < >
_URL_TRAILING = ".,;:!?)]}'"


class SignatureError(ValueError):
    pass


@dataclass(frozen=True)
class InlineImage:
    data: bytes
    mime: str             # image/png, image/jpeg or image/gif
    filename: str
    content_id: str       # the src="cid:..." the HTML points at
    width: int
    height: int


@dataclass(frozen=True)
class Signature:
    logo: InlineImage | None
    alt: str
    link: str
    direction: str        # rtl, ltr or auto
    # The sender card. Shown when any of photo, website or linkedin is set.
    photo: InlineImage | None = None
    name: str = ""
    role: str = ""
    company: str = ""
    website: str = ""
    linkedin: str = ""
    footer_lines: tuple[str, ...] = ()   # the compliance footer, shown as small print

    @property
    def images(self) -> tuple[InlineImage, ...]:
        return tuple(i for i in (self.photo, self.logo) if i)

    @property
    def has_card(self) -> bool:
        return bool(self.photo or self.website or self.linkedin)

    # The logo's own fields, as before the card existed.
    data = property(lambda self: self.logo.data if self.logo else b"")
    mime = property(lambda self: self.logo.mime if self.logo else "")
    filename = property(lambda self: self.logo.filename if self.logo else "")
    content_id = property(lambda self: self.logo.content_id if self.logo else "")
    width = property(lambda self: self.logo.width if self.logo else 0)
    height = property(lambda self: self.logo.height if self.logo else 0)


def _settings(config):
    email = getattr(getattr(config, "channels", None), "email", None)
    return getattr(email, "signature", None)


def _load_image(path_text: str, what: str, width: int, prefix: str) -> InlineImage:
    try:
        path = Path(path_text).expanduser()
        if not path.is_absolute():
            path = PROJECT_ROOT / path
        size = path.stat().st_size
        if size > MAX_LOGO_BYTES:
            raise SignatureError(
                f"{what} {path.name} is {size // 1000} KB; keep it under "
                f"{MAX_LOGO_BYTES // 1000} KB")
        data = path.read_bytes()
    except FileNotFoundError:
        raise SignatureError(f"{what} file not found: {path}") from None
    except (OSError, RuntimeError, ValueError) as e:   # ~nouser, a NUL in the path
        raise SignatureError(f"{what} file can't be read: {path_text} ({e})") from None
    mime = _image_type(data)
    if not mime:
        raise SignatureError(f"{what} {path.name} isn't a PNG, JPEG or GIF image")
    size_px = _image_size(data, mime)
    # A header with no usable size is a corrupt file, which would show as a
    # broken image in every email.
    if not size_px or not all(0 < n <= MAX_LOGO_PIXELS for n in size_px):
        raise SignatureError(f"{what} {path.name} is a damaged image")
    return InlineImage(
        data=data, mime=mime, filename=path.name,
        content_id=f"{prefix}-{hashlib.sha256(data).hexdigest()[:16]}",
        width=width, height=round(width * size_px[1] / size_px[0]),
    )


def load_signature(config) -> Signature | None:
    """The configured signature, or None when there isn't one. Raises
    SignatureError when there is one but its logo or photo can't be used."""
    settings = _settings(config)
    logo_path = (getattr(settings, "logo", "") or "").strip()
    photo_path = (getattr(settings, "photo", "") or "").strip()
    persona = getattr(config, "persona", None)
    website = (getattr(settings, "website", "") or "").strip()
    # Only what's set here: a LinkedIn on the persona alone mustn't turn
    # plain-text email into HTML with links.
    linkedin = (getattr(settings, "linkedin", "") or "").strip()
    if not (logo_path or photo_path or website or linkedin):
        return None
    logo = (_load_image(logo_path, "logo", int(getattr(settings, "width", 120) or 120), "logo")
            if logo_path else None)
    photo = (_load_image(photo_path, "photo", int(getattr(settings, "photo_size", 72) or 72), "photo")
             if photo_path else None)
    company = getattr(persona, "company", "") or ""
    if company.strip().lower() == "your company":
        company = ""
    try:
        from sellbird.config import compliance_footer_lines
        footer = tuple(compliance_footer_lines(config))
    except Exception:
        footer = ()
    return Signature(
        logo=logo,
        alt=(getattr(settings, "alt", "") or company or "logo").strip(),
        link=(getattr(settings, "link", "") or "").strip(),
        direction=(getattr(settings, "direction", "") or "auto").strip().lower(),
        photo=photo,
        name=(getattr(persona, "name", "") or "").strip(),
        role=(getattr(persona, "role", "") or "").strip(),
        company=company.strip(),
        website=website,
        linkedin=linkedin,
        footer_lines=footer,
    )


def signature_problem(config) -> str:
    """Why the configured signature can't be used, or "" when it can (or
    when there's none)."""
    try:
        load_signature(config)
    except SignatureError as e:
        return str(e)
    return ""


_INK = "#1B1A2E"
_MUTED = "#6B6B7B"
_LINK = "#1F6FB2"


def _split_footer(body: str, footer_lines) -> tuple[str, list[str]]:
    """The body without the compliance footer at its end, and that footer."""
    text = body.replace("\r\n", "\n").rstrip()
    footer = "\n".join(footer_lines)
    if footer and text.endswith(footer):
        return text[: -len(footer)].rstrip(), list(footer_lines)
    return text, []


def _drop_sign_off(paragraphs: list[str], name: str) -> list[str]:
    """The card carries the sender's full name, so a last paragraph that is
    only their name (or first name) would say it twice."""
    if not paragraphs or not name:
        return paragraphs
    last = paragraphs[-1].strip().rstrip(".,")
    if last.lower() in {name.lower(), name.split()[0].lower()}:
        return paragraphs[:-1]
    return paragraphs


def _display_url(url: str) -> str:
    return re.sub(r"^https?://(www\.)?", "", url).rstrip("/")


def _card(sig: Signature) -> str:
    a = f'color:{_LINK};text-decoration:none'
    name = html.escape(sig.name or sig.company, quote=False)
    if sig.linkedin and name:
        name = f'<a href="{html.escape(sig.linkedin)}" style="color:{_INK};text-decoration:none">{name}</a>'
    role = ", ".join(html.escape(x, quote=False) for x in (sig.role, sig.company if sig.name else "") if x)
    links = []
    if sig.website:
        links.append(f'<a href="{html.escape(sig.website)}" style="{a}">'
                     f'{html.escape(_display_url(sig.website), quote=False)}</a>')
    if sig.linkedin:
        links.append(f'<a href="{html.escape(sig.linkedin)}" style="{a}">LinkedIn</a>')
    photo = ""
    if sig.photo:
        size = sig.photo.width
        photo = (
            f'<td style="padding:0 14px 0 0;vertical-align:middle">'
            f'<img src="cid:{sig.photo.content_id}" width="{size}" height="{size}" '
            f'alt="{html.escape(sig.name)}" '
            f'style="display:block;border:0;width:{size}px;height:{size}px;'
            f'border-radius:50%;object-fit:cover"></td>'
        )
    rule = "border-left:2px solid #E3E6EE;padding-left:14px;" if photo else ""
    lines = [f'<div style="font-size:15px;font-weight:bold;color:{_INK}">{name}</div>'] if name else []
    if role:
        lines.append(f'<div style="font-size:13px;color:{_MUTED}">{role}</div>')
    if links:
        lines.append(f'<div style="font-size:13px;padding-top:4px">'
                     + f' <span style="color:#C4C7D0">&middot;</span> '.join(links) + "</div>")
    return (
        '<table cellpadding="0" cellspacing="0" border="0" role="presentation" '
        'style="margin-top:1.25em;border-collapse:collapse"><tr>'
        f'{photo}<td style="{rule}vertical-align:middle;line-height:1.45">'
        + "".join(lines) + "</td></tr></table>"
    )


def render_html(body: str, sig: Signature) -> str:
    """The email as HTML: Orqad AI Reach's text, the sender card and logo,
    then the compliance footer as small print."""
    text, footer = _split_footer(body, sig.footer_lines)
    paragraphs = [p for p in re.split(r"\n[ \t]*\n", text.strip()) if p.strip()]
    if sig.has_card:
        paragraphs = _drop_sign_off(paragraphs, sig.name)
    text_html = "\n".join(
        f'<p style="margin:0 0 1em 0">{_paragraph(p)}</p>' for p in paragraphs
    )
    parts = [text_html]
    if sig.has_card:
        parts.append(_card(sig))
    if sig.logo:
        img = (
            f'<img src="cid:{sig.logo.content_id}" width="{sig.logo.width}" height="{sig.logo.height}" '
            f'alt="{html.escape(sig.alt)}" '
            f'style="display:block;border:0;width:{sig.logo.width}px;height:auto">'
        )
        if sig.link:
            img = f'<a href="{html.escape(sig.link)}">{img}</a>'
        parts.append(f'<div style="margin-top:1.5em">{img}</div>')
    if footer:
        parts.append(
            f'<div style="margin-top:24px;padding-top:10px;border-top:1px solid #E3E6EE;'
            f'font-size:11px;line-height:1.5;color:#8A8D99">'
            + "<br>\n".join(html.escape(line, quote=False) for line in footer)
            + "</div>"
        )
    if sig.direction == "auto":
        direction = 'dir="auto"'
    else:
        # Outlook's desktop renderer ignores dir="auto" and reads the style.
        align = "right" if sig.direction == "rtl" else "left"
        direction = f'dir="{sig.direction}" style="direction:{sig.direction};text-align:{align}"'
    return (
        '<!DOCTYPE html>\n<html><head><meta charset="utf-8"></head><body>\n'
        f'<div {direction}>\n'
        f'<div style="font-family:Arial,Helvetica,sans-serif;font-size:14px;line-height:1.5;color:{_INK}">\n'
        + "\n".join(parts) +
        "\n</div>\n</div>\n</body></html>\n"
    )


def set_body(msg: EmailMessage, body: str, sig: Signature | None):
    """Plain text alone, or with a signature: plain text plus an HTML
    alternative that carries the logo as an inline image."""
    msg.set_content(body)
    if sig is None:
        return
    msg.add_alternative(render_html(body, sig), subtype="html")
    for image in sig.images:
        maintype, subtype = image.mime.split("/")
        msg.get_payload()[-1].add_related(
            image.data, maintype=maintype, subtype=subtype,
            cid=f"<{image.content_id}>", filename=image.filename, disposition="inline",
        )


def _paragraph(text: str) -> str:
    out, pos = [], 0
    for m in _URL.finditer(text):
        url = m.group(0).rstrip(_URL_TRAILING)
        if len(url) <= len("https://"):
            continue
        out.append(html.escape(text[pos:m.start()], quote=False))
        out.append(f'<a href="{html.escape(url)}">{html.escape(url, quote=False)}</a>')
        pos = m.start() + len(url)
    out.append(html.escape(text[pos:], quote=False))
    return "".join(out).replace("\n", "<br>\n")


def _image_type(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return ""


def _image_size(data: bytes, mime: str) -> tuple[int, int] | None:
    """(width, height) from the image's header, or None."""
    if mime == "image/png" and len(data) >= 24 and data[12:16] == b"IHDR":
        return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    if mime == "image/gif" and len(data) >= 10:
        return int.from_bytes(data[6:8], "little"), int.from_bytes(data[8:10], "little")
    if mime == "image/jpeg":
        i = 2
        while i + 9 < len(data):
            if data[i] != 0xFF:
                return None
            marker = data[i + 1]
            length = int.from_bytes(data[i + 2:i + 4], "big")
            # Start-of-frame markers carry the size; C4, C8 and CC don't.
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                return int.from_bytes(data[i + 7:i + 9], "big"), int.from_bytes(data[i + 5:i + 7], "big")
            i += 2 + length
    return None
