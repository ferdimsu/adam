"""Writes the README's diagram in a light and a dark version: python3 diagram.py"""
from pathlib import Path

THEMES = {
    "light": dict(panel="#f6f8fa", line="#d0d7de", box="#ffffff", ink="#1f2328", muted="#59636e",
                  accent="#0f766e", wash="#e6f4f1", chip="#eef1f4"),
    "dark": dict(panel="#161b22", line="#30363d", box="#0d1117", ink="#e6edf3", muted="#9198a1",
                 accent="#3fb9a6", wash="#12312d", chip="#21262d"),
}
FONT = "-apple-system, BlinkMacSystemFont, 'Segoe UI', Helvetica, Arial, sans-serif"


def svg(c: dict[str, str]) -> str:
    def box(x, y, w, h, r=10, fill=None, stroke=None, sw=1.2):
        return (f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{r}" fill="{fill or c["box"]}" '
                f'stroke="{stroke or c["line"]}" stroke-width="{sw}"/>')

    def text(x, y, s, size=13, weight=400, fill=None, anchor="start", spacing=None):
        extra = f' letter-spacing="{spacing}"' if spacing else ""
        return (f'<text x="{x}" y="{y}" font-size="{size}" font-weight="{weight}" fill="{fill or c["ink"]}" '
                f'text-anchor="{anchor}"{extra}>{s}</text>')

    def arrow(d):
        return (f'<path d="{d}" fill="none" stroke="{c["accent"]}" stroke-width="1.8" '
                f'stroke-linejoin="round" marker-end="url(#a)"/>')

    def row(y, title, sub):
        return "".join([box(646, y, 188, 64, 8), text(662, y + 27, title, 14, 600),
                        text(662, y + 46, sub, 11.5, 400, c["muted"])])

    def chip(x, y, w, s):
        return (f'<rect x="{x}" y="{y}" width="{w}" height="28" rx="14" fill="{c["chip"]}"/>'
                + text(x + w / 2, y + 18.5, s, 12, 500, anchor="middle"))

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1200 580" font-family="{FONT}" role="img" '
        'aria-label="You talk to the loop, which is Claude Code or Codex, unmodified. The loop reaches the '
        "daemon's tools, which drive the browser and the vault. Model calls go from the loop straight to the "
        'provider. The desk sends you a link when the agent needs a person.">',
        f'<defs><marker id="a" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="7" markerHeight="7" '
        f'orient="auto-start-reverse"><path d="M0 0.8 L9 5 L0 9.2 z" fill="{c["accent"]}"/></marker></defs>',

        # the cell
        box(300, 60, 574, 480, 16, c["panel"]),
        text(324, 94, "ONE CELL = ONE AGENT", 11.5, 700, c["muted"], spacing="0.09em"),

        # the loop
        box(324, 120, 260, 350, 12, c["box"], c["accent"], 1.8),
        text(344, 150, "LOOP", 11, 700, c["accent"], spacing="0.09em"),
        text(344, 186, "Claude Code or Codex", 19, 650),
        text(344, 210, "the provider's own program,", 12.5, 400, c["muted"]),
        text(344, 228, "unmodified, signed in by you", 12.5, 400, c["muted"]),
        f'<line x1="344" y1="252" x2="564" y2="252" stroke="{c["line"]}" stroke-width="1"/>',
        text(344, 280, "What Adam gives it", 12, 600, c["muted"]),
        chip(344, 296, 104, "an LLM wiki"), chip(458, 296, 106, "a workspace"),
        chip(344, 334, 104, "a manager"), chip(458, 334, 106, "wake-ups"),
        text(344, 398, "Writes only its wiki, its workspace", 12, 400, c["muted"]),
        text(344, 415, "and its own home folder.", 12, 400, c["muted"]),

        # the daemon
        box(630, 120, 220, 350, 12),
        text(650, 150, "DAEMON", 11, 700, c["muted"], spacing="0.09em"),
        row(164, "Tools", "what the agent can call"),
        row(238, "Browser", "stock or yours, with proxies"),
        row(312, "Vault", "accounts, secrets, a card"),
        row(386, "Desk", "a person takes over a tab"),

        # you
        box(30, 120, 190, 136, 12, c["wash"], c["accent"], 1.2),
        text(50, 156, "You", 19, 650),
        text(50, 184, "a goal", 12.5, 400, c["muted"]),
        text(50, 204, "accounts and a card", 12.5, 400, c["muted"]),
        text(50, 224, "a few minutes when it asks", 12.5, 400, c["muted"]),

        # outside
        box(930, 112, 240, 84, 12),
        text(950, 146, "Anthropic or OpenAI", 15, 650),
        text(950, 170, "the model, on your own account", 12, 400, c["muted"]),
        box(930, 228, 240, 84, 12),
        text(950, 262, "The web", 15, 650),
        text(950, 286, "shops, inboxes, dashboards", 12, 400, c["muted"]),

        # arrows
        arrow("M220 196 H322"), text(271, 187, "terminal", 12, 500, c["muted"], "middle"),
        arrow("M584 196 H644"), text(614, 187, "tools", 12, 500, c["muted"], "middle"),
        arrow("M834 270 H928"), text(881, 261, "pages", 12, 500, c["muted"], "middle"),
        arrow("M530 120 V86 H1050 V110"), text(790, 78, "model calls, straight to the provider", 12, 500, c["muted"], "middle"),
        arrow("M740 470 V512 H125 V258"), text(430, 503, "a link, when it needs a person", 12, 500, c["muted"], "middle"),
        "</svg>",
    ]
    return "\n".join(parts) + "\n"


here = Path(__file__).parent
for name, colours in THEMES.items():
    (here / f"adam-{name}.svg").write_text(svg(colours), encoding="utf-8")
