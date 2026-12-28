"""Shared Qt palette and accessible colour tokens for both ADB Team GUI clients."""

from dataclasses import dataclass
from types import MappingProxyType

from PyQt6.QtCore import QObject
from PyQt6.QtGui import QColor, QPalette


@dataclass(frozen=True)
class Tone:
    background: str
    border: str
    foreground: str


# The interface intentionally keeps its light brand surfaces under a dark Windows
# colour scheme. Explicit Qt palette roles prevent native dark foreground roles
# from leaking into those surfaces.
BRAND_COLORS = {
    "canvas": "#edf2f8",
    "content": "#f2f5fa",
    "surface": "#ffffff",
    "text": "#12233b",
    "widget_text": "#243449",
    "secondary": "#5f7189",
    "button_text": "#33465f",
    "disabled_text": "#53657e",
    "disabled_surface": "#eef2f7",
    "disabled_border": "#cbd5e1",
    "input": "#f8fafd",
    "input_focus": "#ffffff",
    "placeholder": "#5f7189",
    "selection": "#2563eb",
    "selection_text": "#ffffff",
    "tooltip_surface": "#11243c",
    "tooltip_text": "#f2f7ff",
    "sidebar": "#10233b",
    "sidebar_hint": "#8ba3bd",
    "sidebar_disabled": "#7d97b5",
    "sidebar_disabled_surface": "#142a44",
    "sidebar_primary_disabled": "#93aecb",
    "sidebar_primary_disabled_surface": "#1b344f",
    "progress_track": "#e6edf6",
    "progress_fill": "#2f6fde",
    "update_disabled_surface": "#5d7294",
    "update_disabled_text": "#ffffff",
}

TONES = MappingProxyType({
    "success": Tone("#e7f7ef", "#b8e4d1", "#0b7a57"),
    "warning": Tone("#fff4e3", "#f0d3a3", "#a15c07"),
    "danger": Tone("#fdeeee", "#f4c9c9", "#b42318"),
    "info": Tone("#e8f2ff", "#c7dcf4", "#285a8c"),
    "blue": Tone("#eaf2ff", "#c4daf8", "#1d55bd"),
    "neutral": Tone("#f1f4f8", "#dce4ee", "#56687f"),
    "pending": Tone("#eef3fa", "#d4e0ef", "#426184"),
    "unknown": Tone("#fdf2e8", "#f1d4b1", "#98510a"),
})

# These are the combinations asserted by the automated accessibility tests.
# Disabled labels are included because several controls carry operational state;
# decorative borders are assessed separately through the semantic foregrounds.
TEXT_CONTRAST_CONTRACTS = MappingProxyType({
    "brand widget text on canvas": ("#243449", "#edf2f8", 4.5),
    "brand title on surface": ("#12233b", "#ffffff", 4.5),
    "brand secondary on canvas": ("#5f7189", "#f2f5fa", 4.5),
    "brand secondary on surface": ("#5f7189", "#ffffff", 4.5),
    "brand secondary on grey strip": ("#5f7189", "#f1f4f8", 4.5),
    "input text on input surface": ("#243449", "#f8fafd", 4.5),
    "input text on focused surface": ("#243449", "#ffffff", 4.5),
    "placeholder on input surface": ("#5f7189", "#f8fafd", 4.5),
    "primary button text": ("#ffffff", "#2563eb", 4.5),
    "regular button text": ("#33465f", "#ffffff", 4.5),
    "button hover text": ("#1f5fd1", "#f5f9ff", 4.5),
    "button selected text": ("#1e5bc6", "#eaf3ff", 4.5),
    "button pressed text": ("#33465f", "#eaf2ff", 4.5),
    "disabled button text": ("#53657e", "#eef2f7", 4.5),
    "disabled input text": ("#53657e", "#eef2f7", 4.5),
    "disabled sidebar action": ("#7d97b5", "#142a44", 4.5),
    "disabled sidebar primary": ("#93aecb", "#1b344f", 4.5),
    "sidebar secondary hint": ("#8ba3bd", "#10233b", 4.5),
    "tooltip text": ("#f2f7ff", "#11243c", 4.5),
    "table header on hover": ("#1d55bd", "#edf4ff", 4.5),
    "table selection": ("#17396b", "#e8f2ff", 4.5),
    "native selection": ("#ffffff", "#2563eb", 4.5),
    "success label": ("#0b7a57", "#e7f7ef", 4.5),
    "warning label": ("#a15c07", "#fff4e3", 4.5),
    "danger label": ("#b42318", "#fdeeee", 4.5),
    "info label": ("#1d55bd", "#eaf2ff", 4.5),
    "neutral label": ("#56687f", "#f1f4f8", 4.5),
    "pending label": ("#426184", "#eef3fa", 4.5),
    "unknown label": ("#98510a", "#fdf2e8", 4.5),
    "inline notice": ("#426184", "#eef4ff", 4.5),
    "inline error": ("#b5431c", "#ffffff", 4.5),
    "update dialog text": ("#586b82", "#f4f7fb", 4.5),
    "update normal button": ("#33465f", "#ffffff", 4.5),
    "update primary button": ("#ffffff", "#2f6fde", 4.5),
    "update disabled primary": ("#ffffff", "#5d7294", 4.5),
    "admin inactive lease": ("#5f7189", "#ffffff", 4.5),
    "admin stopped metric": ("#475569", "#ffffff", 4.5),
})

GRAPHIC_CONTRAST_CONTRACTS = MappingProxyType({
    "progress fill against track": ("#2f6fde", "#e6edf6", 3.0),
    "success indicator": ("#0b7a57", "#e7f7ef", 3.0),
    "warning indicator": ("#a15c07", "#fff4e3", 3.0),
    "danger indicator": ("#b42318", "#fdeeee", 3.0),
    "info indicator": ("#285a8c", "#e8f2ff", 3.0),
    "neutral indicator": ("#56687f", "#f1f4f8", 3.0),
    "idle status dot": ("#5f7189", "#ffffff", 3.0),
    "busy status dot": ("#3b82f6", "#eef5ff", 3.0),
    "online status dot": ("#0b7a57", "#e7f7ef", 3.0),
    "error status dot": ("#ef4444", "#fdeeee", 3.0),
    "running metric accent": ("#047857", "#ffffff", 3.0),
    "stopped metric accent": ("#64748b", "#ffffff", 3.0),
    "error metric accent": ("#b91c1c", "#ffffff", 3.0),
    "pending metric accent": ("#b45309", "#ffffff", 3.0),
    "outdated metric accent": ("#c2410c", "#ffffff", 3.0),
    "busy metric accent": ("#4338ca", "#ffffff", 3.0),
})


def _normalized(hex_colour):
    value = str(hex_colour).strip()
    if value.startswith("#") and len(value) == 7:
        return value.lower()
    colour = QColor(value)
    return ("#%02x%02x%02x" % (colour.red(), colour.green(), colour.blue())).lower()


def relative_luminance(hex_colour):
    """WCAG 2.x relative luminance for an opaque sRGB colour."""
    channels = []
    for offset in (1, 3, 5):
        value = int(_normalized(hex_colour)[offset:offset + 2], 16) / 255.0
        channels.append(value / 12.92 if value <= 0.04045
                        else ((value + 0.055) / 1.055) ** 2.4)
    return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]


def contrast_ratio(foreground, background):
    """WCAG contrast ratio from 1:1 to 21:1; alpha is deliberately rejected."""
    first = relative_luminance(foreground)
    second = relative_luminance(background)
    return (max(first, second) + 0.05) / (min(first, second) + 0.05)


def brand_palette():
    """Return the light brand palette used regardless of Windows colour mode."""
    palette = QPalette()
    active = {
        QPalette.ColorRole.Window: BRAND_COLORS["canvas"],
        QPalette.ColorRole.WindowText: BRAND_COLORS["widget_text"],
        QPalette.ColorRole.Base: BRAND_COLORS["input"],
        QPalette.ColorRole.AlternateBase: BRAND_COLORS["content"],
        QPalette.ColorRole.Text: BRAND_COLORS["widget_text"],
        QPalette.ColorRole.Button: BRAND_COLORS["surface"],
        QPalette.ColorRole.ButtonText: BRAND_COLORS["button_text"],
        QPalette.ColorRole.BrightText: BRAND_COLORS["surface"],
        QPalette.ColorRole.Light: "#ffffff",
        QPalette.ColorRole.Midlight: "#eef2f7",
        QPalette.ColorRole.Mid: "#d5dfec",
        QPalette.ColorRole.Dark: "#aab8c9",
        QPalette.ColorRole.Shadow: "#7f90a5",
        QPalette.ColorRole.Highlight: BRAND_COLORS["selection"],
        QPalette.ColorRole.HighlightedText: BRAND_COLORS["selection_text"],
        QPalette.ColorRole.ToolTipBase: BRAND_COLORS["tooltip_surface"],
        QPalette.ColorRole.ToolTipText: BRAND_COLORS["tooltip_text"],
        QPalette.ColorRole.PlaceholderText: BRAND_COLORS["placeholder"],
        QPalette.ColorRole.Link: "#1e5cc9",
        QPalette.ColorRole.LinkVisited: "#5b4aa3",
    }
    disabled = {
        QPalette.ColorRole.Window: BRAND_COLORS["canvas"],
        QPalette.ColorRole.WindowText: BRAND_COLORS["disabled_text"],
        QPalette.ColorRole.Base: BRAND_COLORS["disabled_surface"],
        QPalette.ColorRole.AlternateBase: BRAND_COLORS["disabled_surface"],
        QPalette.ColorRole.Text: BRAND_COLORS["disabled_text"],
        QPalette.ColorRole.Button: BRAND_COLORS["disabled_surface"],
        QPalette.ColorRole.ButtonText: BRAND_COLORS["disabled_text"],
        QPalette.ColorRole.BrightText: BRAND_COLORS["surface"],
        QPalette.ColorRole.Light: "#ffffff",
        QPalette.ColorRole.Midlight: "#eef2f7",
        QPalette.ColorRole.Mid: "#d5dfec",
        QPalette.ColorRole.Dark: "#aab8c9",
        QPalette.ColorRole.Shadow: "#7f90a5",
        QPalette.ColorRole.Highlight: "#566d91",
        QPalette.ColorRole.HighlightedText: "#ffffff",
        QPalette.ColorRole.ToolTipBase: BRAND_COLORS["tooltip_surface"],
        QPalette.ColorRole.ToolTipText: BRAND_COLORS["tooltip_text"],
        QPalette.ColorRole.PlaceholderText: BRAND_COLORS["disabled_text"],
        QPalette.ColorRole.Link: "#566d91",
        QPalette.ColorRole.LinkVisited: "#566d91",
    }
    for role, value in active.items():
        palette.setColor(QPalette.ColorGroup.Active, role, QColor(value))
        palette.setColor(QPalette.ColorGroup.Inactive, role, QColor(value))
    for role, value in disabled.items():
        palette.setColor(QPalette.ColorGroup.Disabled, role, QColor(value))
    return palette


class _PaletteGuard(QObject):
    """Restore brand roles if Windows reports a colour-scheme change."""

    def __init__(self, app):
        super().__init__(app)
        self.app = app
        self.app.styleHints().colorSchemeChanged.connect(self.restore)

    def restore(self, *_):
        self.app.setPalette(brand_palette())


def apply_application_theme(app):
    """Install Fusion plus isolated brand palette roles and live-change guard."""
    if app is None:
        return None
    if app.style().objectName().lower() != "fusion":
        app.setStyle("Fusion")
    app.setPalette(brand_palette())
    guard = getattr(app, "_adbtool_palette_guard", None)
    if guard is None:
        guard = _PaletteGuard(app)
        app._adbtool_palette_guard = guard
    guard.restore()
    return guard
