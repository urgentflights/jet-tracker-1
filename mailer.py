"""Outgoing email for ParaFlight Jet Tracker 1 (password-reset links). Configure ONE provider with env vars:

  RESEND_API_KEY + MAIL_FROM            https://resend.com  (HTTPS API)
  BREVO_API_KEY  + MAIL_FROM            https://brevo.com   (HTTPS API; a single verified sender address is enough)
  SENDGRID_API_KEY + MAIL_FROM          https://sendgrid.com (HTTPS API)
  SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASS, SMTP_FROM (or MAIL_FROM)
      SMTP_PORT 465 = implicit TLS, anything else = STARTTLS (SMTP_STARTTLS=0 only for a local test relay). Render FREE web services block outbound 25/465/587,
      so on the free plan use an HTTPS API above or a relay on port 2525.
MAIL_FROM is "Name <address>" or just an address. With nothing set, configured() is False and nothing is sent."""
import json, os, smtplib, ssl, threading, urllib.request, urllib.error
from email.message import EmailMessage
from email.utils import parseaddr, formataddr

def log(*a): print('[mail]', *a, flush=True)

def provider():
    e = os.environ.get
    if e('RESEND_API_KEY'): return 'resend'
    if e('BREVO_API_KEY'): return 'brevo'
    if e('SENDGRID_API_KEY'): return 'sendgrid'
    if e('SMTP_HOST'): return 'smtp'
    return None

def sender():
    raw = os.environ.get('MAIL_FROM') or os.environ.get('SMTP_FROM') or os.environ.get('SMTP_USER') or ''
    name, addr = parseaddr(raw)
    return (name or 'ParaFlight Jet Tracker'), addr

def configured():
    p = provider(); return bool(p and sender()[1])

def _post(url, headers, body):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=dict(headers, **{'Content-Type': 'application/json', 'User-Agent': 'ParaFlightJetTracker1/1.0'}), method='POST')
    with urllib.request.urlopen(req, timeout=20) as r: return r.status

def send(to, subject, text, html=None):
    """Send synchronously; returns True on success. Never raises."""
    p = provider(); name, addr = sender()
    if not p or not addr: log('not configured; not sending'); return False
    try:
        if p == 'resend':
            _post('https://api.resend.com/emails', {'Authorization': 'Bearer ' + os.environ['RESEND_API_KEY']},
                  {'from': formataddr((name, addr)), 'to': [to], 'subject': subject, 'text': text, **({'html': html} if html else {})})
        elif p == 'brevo':
            _post('https://api.brevo.com/v3/smtp/email', {'api-key': os.environ['BREVO_API_KEY'], 'accept': 'application/json'},
                  {'sender': {'name': name, 'email': addr}, 'to': [{'email': to}], 'subject': subject, 'textContent': text, **({'htmlContent': html} if html else {})})
        elif p == 'sendgrid':
            _post('https://api.sendgrid.com/v3/mail/send', {'Authorization': 'Bearer ' + os.environ['SENDGRID_API_KEY']},
                  {'personalizations': [{'to': [{'email': to}]}], 'from': {'email': addr, 'name': name}, 'subject': subject,
                   'content': [{'type': 'text/plain', 'value': text}] + ([{'type': 'text/html', 'value': html}] if html else [])})
        else:
            m = EmailMessage(); m['From'] = formataddr((name, addr)); m['To'] = to; m['Subject'] = subject; m.set_content(text)
            if html: m.add_alternative(html, subtype='html')
            host = os.environ['SMTP_HOST']; port = int(os.environ.get('SMTP_PORT') or 587); ctx = ssl.create_default_context()
            S = smtplib.SMTP_SSL(host, port, context=ctx, timeout=20) if port == 465 else smtplib.SMTP(host, port, timeout=20)
            with S as c:
                if port != 465 and os.environ.get('SMTP_STARTTLS', '1') != '0': c.starttls(context=ctx)
                if os.environ.get('SMTP_USER'): c.login(os.environ['SMTP_USER'], os.environ.get('SMTP_PASS') or '')
                c.send_message(m)
        log('sent via', p); return True
    except urllib.error.HTTPError as e:
        log('send failed', p, e.code, e.read()[:300]); return False
    except Exception as e:
        log('send failed', p, type(e).__name__, str(e)[:200]); return False

def send_async(*a, **k): threading.Thread(target=send, args=a, kwargs=k, daemon=True).start()
