"""The consent page the operator confirms before a client gets a token.

A single local HTML form: it renders the pending request (client name, scopes,
resource) and posts the administrator password back. No JavaScript and no
templating engine — the page is rendered by string substitution, and every
interpolated value is escaped, because the client name and scope list come from
the registering client, not from us.
"""
from __future__ import annotations

from html import escape

from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse

from rag_store.gateway.oauth_provider import SimpleOAuthProvider

_CSP = ("default-src 'none'; style-src 'unsafe-inline'; form-action 'self'")

_STYLE = """
:root { color-scheme: light dark; --fg:#1a1a1a; --muted:#666; --line:#ddd; --accent:#2b6cb0; }
@media (prefers-color-scheme: dark) { :root { --fg:#e8e8e8; --muted:#999; --line:#3a3a3a; --accent:#63b3ed; } }
body { font: 15px/1.6 system-ui, -apple-system, "Segoe UI", sans-serif; color: var(--fg);
       max-width: 34rem; margin: 6vh auto; padding: 0 1.25rem; }
h1 { font-size: 1.25rem; margin: 0 0 1.5rem; }
dl { display: grid; grid-template-columns: max-content 1fr; gap: .6rem 1.25rem; margin: 0 0 1.75rem; }
dt { color: var(--muted); }
dd { margin: 0; overflow-wrap: anywhere; }
code { background: color-mix(in srgb, var(--fg) 8%, transparent); padding: .1rem .4rem;
       border-radius: 4px; font-size: .9em; }
input[type=password] { width: 100%; padding: .55rem .7rem; border: 1px solid var(--line);
       border-radius: 6px; font: inherit; background: transparent; color: inherit; }
.actions { display: flex; gap: .75rem; margin-top: 1.5rem; }
button { font: inherit; padding: .55rem 1.1rem; border-radius: 6px; border: 1px solid var(--line);
       background: transparent; color: inherit; cursor: pointer; }
button.primary { background: var(--accent); border-color: var(--accent); color: #fff; }
.notice { border: 1px solid var(--line); border-radius: 6px; padding: 1rem 1.25rem; }
.notice p { margin: 0; }
"""


def _page(title: str, body: str) -> HTMLResponse:
    html = (
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        f"<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        f"<title>{escape(title)}</title><style>{_STYLE}</style></head>"
        f"<body><h1>{escape(title)}</h1>{body}</body></html>")
    return HTMLResponse(html, headers={"Content-Security-Policy": _CSP,
                                      "Cache-Control": "no-store"})


def _error_page(message: str, status: int = 400) -> HTMLResponse:
    body = f'<div class="notice"><p>{escape(message)}</p></div>'
    response = _page("Authorization error", body)
    response.status_code = status
    return response


def _render_consent(provider: SimpleOAuthProvider, request_id: str,
                    pending) -> HTMLResponse:
    scopes = ", ".join(escape(scope) for scope in pending.scopes) or "—"
    resource = escape(pending.resource) if pending.resource else "any resource"
    body = f"""
<dl>
  <dt>Client</dt><dd>{escape(pending.client_name)}</dd>
  <dt>Client ID</dt><dd><code>{escape(pending.client_id)}</code></dd>
  <dt>Scopes</dt><dd>{scopes}</dd>
  <dt>Resource</dt><dd>{resource}</dd>
</dl>
<form method="post" action="{escape(provider.consent_path)}">
  <input type="hidden" name="request_id" value="{escape(request_id)}">
  <label for="password">Administrator password</label>
  <input id="password" type="password" name="password" autocomplete="current-password" required autofocus>
  <div class="actions">
    <button type="submit" name="decision" value="approve" class="primary">Approve</button>
    <button type="submit" name="decision" value="deny">Deny</button>
  </div>
</form>"""
    return _page("Authorize this client", body)


async def consent_endpoint(provider: SimpleOAuthProvider, request: Request):
    """GET renders the form; POST approves or denies.

    The password travels in the form body over the loopback interface. The
    gateway refuses to bind a non-loopback host in this mode, so it is never
    exposed beyond the operator's machine.
    """
    if request.method == "GET":
        request_id = request.query_params.get("request_id", "")
        if not request_id:
            return _error_page("missing request_id")
        pending = provider.pending(request_id)
        if pending is None:
            return _error_page(
                "This authorization request is unknown or has expired. "
                "Start the sign-in again from your MCP client.", status=404)
        return _render_consent(provider, request_id, pending)

    form = await request.form()
    request_id = str(form.get("request_id", ""))
    decision = str(form.get("decision", ""))
    if not request_id:
        return _error_page("missing request_id")
    if decision == "deny":
        redirect = provider.deny(request_id)
        if redirect is None:
            return _error_page("This authorization request has expired.", status=404)
        return RedirectResponse(redirect, status_code=303)
    if decision != "approve":
        return _error_page("unknown decision")
    try:
        redirect = provider.approve(request_id, str(form.get("password", "")))
    except PermissionError as exc:
        # Re-render rather than redirect: the request is still pending.
        pending = provider.pending(request_id)
        if pending is None:
            return _error_page("This authorization request has expired.", status=404)
        response = _render_consent(provider, request_id, pending)
        response.status_code = 403
        response.body = response.body.replace(
            b"<h1>", f'<div class="notice"><p>{escape(str(exc))}</p></div><h1>'.encode(), 1)
        return response
    except KeyError:
        return _error_page("This authorization request has expired.", status=404)
    return RedirectResponse(redirect, status_code=303)
