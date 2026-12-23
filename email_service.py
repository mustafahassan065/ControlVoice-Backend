import resend
from urllib.parse import quote

def _get_first_name(full_name: str) -> str:
    """Safely extract first name — handles 'Sevil Velsha' → 'Sevil'"""
    if not full_name or not full_name.strip():
        return "there"
    parts = full_name.strip().split()
    name = parts[0] if parts else "there"
    # Fix single-letter issue — if name is 1 char, use full name
    if len(name) <= 1:
        return full_name.strip()
    return name
import os
from dotenv import load_dotenv
from sqlalchemy.orm import Session
import models
import json
from datetime import datetime

load_dotenv()

resend.api_key = os.getenv("RESEND_API_KEY")
FROM_EMAIL = f"Rina | Voice Control <{os.getenv('FROM_EMAIL', 'info@voicecontrol.tech')}>"

CATEGORY_LABELS = {
    "pause_control":  "Pause Control",
    "strong_endings": "Strong Endings",
    "pitch_movement": "Pitch Movement",
    "pace_control":   "Pace Control",
}

# ── Shared design tokens (match the reference email image) ──
_BG      = "#F9F8F6"   # cream background
_INK     = "#1A1A1B"   # near-black text
_MUTED   = "#6A6860"   # gray text
_FAINT   = "#9A9890"   # small caps labels
_LINE    = "#E8E4DC"   # hairline dividers
_GOLD    = "#C9A84C"   # accent
_GOLD_LT = "#E8C97A"
_GREEN   = "#2E7D4F"
_RED     = "#C24A3F"
_SERIF   = "Georgia, 'Times New Roman', serif"
_SANS    = "'Inter', Arial, sans-serif"


def _app_link(frontend_url: str, path: str) -> str:
    """Email button link: always goes via /login first, then redirects to `path` after sign-in.
    Avoids 'could not validate credentials' on protected pages opened from email."""
    return f"{frontend_url}/login?next={quote(path, safe='')}"


def _today_practice_link(frontend_url: str, sentence: str = "", audio_url: str = "", focus: str = "") -> str:
    """Daily-practice buttons: /login first, then straight to the "Today's Practice"
    section on /exercises (sentence + Rina audio travel in the query string)."""
    parts = []
    if focus:
        parts.append(f"focus={quote(focus, safe='')}")
    if sentence:
        parts.append(f"s={quote(sentence, safe='')}")
    if audio_url:
        parts.append(f"a={quote(audio_url, safe='')}")
    query = "&".join(parts)
    path = "/exercises" + (f"?{query}" if query else "") + "#today-practice"
    return _app_link(frontend_url, path)


def _footer_html(frontend_url: str) -> str:
    """Shared footer — matches reference image: Rina sign-off + Email settings/Unsubscribe."""
    return f"""  <div style="border-top:1px solid {_LINE};margin-top:8px;">
    <div style="padding:28px 0 8px;">
      <p style="font-family:{_SERIF};font-size:18px;font-weight:700;color:{_INK};margin:0;">Rina</p>
      <p style="font-size:13px;color:{_MUTED};margin:4px 0 0;font-family:{_SANS};">Your Voice Control AI Coach</p>
    </div>
    <div style="border-top:1px solid {_LINE};padding:20px 0;text-align:center;">
      <p style="font-size:12px;color:{_FAINT};margin:0;font-family:{_SANS};">
        <a href="{_app_link(frontend_url, '/settings')}" style="color:{_FAINT};text-decoration:none;">Email settings</a>
        &nbsp;&nbsp;&middot;&nbsp;&nbsp;
        <a href="{_app_link(frontend_url, '/settings?unsubscribe=1')}" style="color:{_FAINT};text-decoration:none;">Unsubscribe</a>
      </p>
    </div>
  </div>"""


def _brand_header() -> str:
    return f"""  <div style="padding:36px 0 0;">
    <p style="font-size:11px;letter-spacing:0.22em;text-transform:uppercase;color:{_FAINT};font-weight:600;margin:0;font-family:{_SANS};">VOICE CONTROL AI</p>
  </div>"""


def send_daily_exercise_email(user: models.User, exercise: models.Exercise, db: Session):
    subject = f"Your 3-Minute Voice Exercise — {exercise.title}"
    frontend_url = os.getenv('FRONTEND_URL', 'http://localhost:3000')
    today_url = _today_practice_link(
        frontend_url,
        sentence=exercise.practice_template or "",
        audio_url=getattr(exercise, "correct_audio_url", None) or "",
        focus=exercise.category or "",
    )

    html = f"""<!DOCTYPE html>
<html>
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Daily Voice Exercise</title>
</head>
<body style="margin:0;padding:0;background:{_BG};font-family:{_SERIF};">
  <div style="max-width:560px;margin:0 auto;padding:0 24px 40px;">

{_brand_header()}

    <!-- GREETING -->
    <div style="padding:28px 0 8px;">
      <p style="font-size:26px;color:{_INK};line-height:1.4;margin:0 0 20px;">Hi, {_get_first_name(user.name)},</p>
    </div>

    <!-- HEADLINE -->
    <h1 style="font-family:{_SERIF};font-size:36px;font-weight:700;color:{_INK};margin:0 0 10px;line-height:1.15;">Today's 5-minute practice</h1>
    <p style="font-family:{_SERIF};font-size:16px;color:{_MUTED};margin:0 0 24px;">{CATEGORY_LABELS.get(exercise.category, exercise.category)} &nbsp;&middot;&nbsp; {exercise.title}</p>

    <!-- DIVIDER -->
    <div style="height:1px;background:{_LINE};margin:0 0 32px;"></div>

    <!-- PRACTICE SENTENCE -->
    <p style="font-family:{_SERIF};font-size:22px;font-style:italic;color:{_INK};line-height:1.5;margin:0 0 32px;">&ldquo;{exercise.practice_template}&rdquo;</p>

    <!-- LISTEN PILL -->
    <div style="margin:0 0 36px;">
      <a href="{today_url}"
         style="display:inline-block;border:1.5px solid {_INK};color:{_INK};padding:11px 26px;border-radius:30px;font-size:14px;font-weight:600;text-decoration:none;font-family:{_SANS};">
        &#9654;&nbsp;&nbsp;Listen to Rina&nbsp;&nbsp;&middot;&nbsp;&nbsp;0:20
      </a>
    </div>

    <!-- DIVIDER -->
    <div style="height:1px;background:{_LINE};margin:0 0 32px;"></div>

    <!-- REPEAT ALOUD -->
    <p style="font-family:{_SERIF};font-size:22px;font-weight:700;color:{_INK};margin:0;">Repeat aloud</p>
    <p style="font-size:15px;color:{_MUTED};margin:6px 0 32px;font-family:{_SERIF};">Replay the example and pause where Rina pauses.</p>

    <!-- TRY YOUR OWN ANSWER -->
    <p style="font-family:{_SERIF};font-size:22px;font-weight:700;color:{_INK};margin:0;">Try your own answer</p>
    <p style="font-size:15px;color:{_MUTED};margin:6px 0 40px;font-family:{_SERIF};">Say it aloud, or record it for feedback in the app.</p>

    <!-- CTA -->
    <a href="{today_url}"
       style="display:block;background:{_INK};color:#FFFFFF;padding:17px 32px;border-radius:10px;font-size:17px;font-weight:600;text-decoration:none;text-align:center;font-family:{_SERIF};margin-bottom:44px;">
      Open today's practice &rarr;
    </a>

{_footer_html(frontend_url)}

  </div>
</body>
</html>
"""

    try:
        response = resend.Emails.send({
            "from": FROM_EMAIL,
            "to": user.email,
            "subject": subject,
            "html": html,
        })

        log = models.EmailLog(
            user_id=user.id,
            email_type="daily_exercise",
            email_subject=subject,
            status="sent",
            resend_id=response.get("id", ""),
        )
        db.add(log)
        db.commit()
        return True

    except Exception as e:
        log = models.EmailLog(
            user_id=user.id,
            email_type="daily_exercise",
            email_subject=subject,
            status="failed",
        )
        db.add(log)
        db.commit()
        print(f"Email error: {e}")
        return False

def send_weekly_progress_email(user: models.User, report: models.Report, prev_report: models.Report, db: Session):
    subject = "Your Weekly Voice Progress Report"
    frontend_url = os.getenv('FRONTEND_URL', 'https://voicecontrol.tech')

    feedback = json.loads(report.feedback) if report.feedback else {}
    prev_auth = round(prev_report.authority_score) if prev_report else round(report.authority_score) - 5
    improvement = round(report.authority_score) - prev_auth
    improvement_text = f"+{improvement}" if improvement >= 0 else str(improvement)
    improvement_color = _GREEN if improvement >= 0 else _RED

    # Personal bests this week
    personal_bests = feedback.get("personal_bests", [])
    pb_html = ""
    if personal_bests:
        rows = "".join(
            f'<p style="font-size:14px;color:{_GREEN};margin:6px 0;font-family:{_SANS};">&#10003; {pb["metric"].title()} Score: {pb["new_score"]}</p>'
            for pb in personal_bests
        )
        pb_html = f"""    <!-- PERSONAL BESTS -->
    <div style="margin:0 0 28px;">
      <p style="font-family:{_SERIF};font-size:22px;font-weight:700;color:{_INK};margin:0 0 6px;">New personal bests this week</p>
      {rows}
    </div>
"""

    html = f"""<!DOCTYPE html>
<html>
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1.0"></head>
<body style="margin:0;padding:0;background:{_BG};font-family:{_SERIF};">
  <div style="max-width:560px;margin:0 auto;padding:0 24px 40px;">

{_brand_header()}

    <!-- GREETING -->
    <div style="padding:28px 0 8px;">
      <p style="font-size:26px;color:{_INK};line-height:1.4;margin:0 0 20px;">Hi, {_get_first_name(user.name)},</p>
    </div>

    <!-- HEADLINE -->
    <h1 style="font-family:{_SERIF};font-size:36px;font-weight:700;color:{_INK};margin:0 0 24px;line-height:1.15;">Your weekly progress</h1>

    <!-- DIVIDER -->
    <div style="height:1px;background:{_LINE};margin:0 0 32px;"></div>

    <!-- AUTHORITY SCORE -->
    <div style="margin:0 0 32px;">
      <p style="font-size:11px;letter-spacing:0.22em;text-transform:uppercase;color:{_FAINT};font-weight:600;margin:0 0 18px;font-family:{_SANS};">AUTHORITY SCORE</p>
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0">
        <tr>
          <td style="text-align:left;">
            <p style="font-size:12px;color:{_FAINT};margin:0 0 4px;font-family:{_SANS};">Last week</p>
            <p style="font-family:{_SERIF};font-size:38px;color:{_FAINT};margin:0;">{prev_auth}</p>
          </td>
          <td style="text-align:center;width:40px;color:{_MUTED};font-size:20px;">&rarr;</td>
          <td style="text-align:left;">
            <p style="font-size:12px;color:{_FAINT};margin:0 0 4px;font-family:{_SANS};">This week</p>
            <p style="font-family:{_SERIF};font-size:38px;color:{_INK};margin:0;font-weight:700;">{round(report.authority_score)}</p>
          </td>
          <td style="text-align:right;">
            <p style="font-family:{_SERIF};font-size:26px;color:{improvement_color};margin:0;font-weight:700;">{improvement_text}</p>
            <p style="font-size:12px;color:{improvement_color};margin:4px 0 0;font-family:{_SANS};">this week</p>
          </td>
        </tr>
      </table>
    </div>

    <!-- DIVIDER -->
    <div style="height:1px;background:{_LINE};margin:0 0 32px;"></div>

{pb_html}
    <!-- SCORE BREAKDOWN -->
    <div style="margin:0 0 32px;">
      <p style="font-size:11px;letter-spacing:0.22em;text-transform:uppercase;color:{_FAINT};font-weight:600;margin:0 0 18px;font-family:{_SANS};">SCORE BREAKDOWN</p>
      {_score_row("Confidence", round(report.confidence_score))}
      {_score_row("Presence",   round(report.presence_score))}
      {_score_row("Leadership", round(report.leadership_score))}
    </div>

    <!-- LEVEL -->
    <div style="margin:0 0 36px;">
      <p style="font-size:11px;letter-spacing:0.22em;text-transform:uppercase;color:{_FAINT};font-weight:600;margin:0 0 8px;font-family:{_SANS};">CURRENT LEVEL</p>
      <p style="font-family:{_SERIF};font-size:24px;font-weight:700;color:{_GOLD};margin:0;">{feedback.get('user_level', 'Developing Presence')}</p>
    </div>

    <!-- CTA -->
    <a href="{_app_link(frontend_url, '/record')}"
       style="display:block;background:{_INK};color:#FFFFFF;padding:17px 32px;border-radius:10px;font-size:17px;font-weight:600;text-decoration:none;text-align:center;font-family:{_SERIF};margin-bottom:44px;">
      Record this week's assessment &rarr;
    </a>

{_footer_html(frontend_url)}

  </div>
</body>
</html>"""

    try:
        response = resend.Emails.send({
            "from":    FROM_EMAIL,
            "to":      user.email,
            "subject": subject,
            "html":    html,
        })
        log = models.EmailLog(
            user_id=user.id, email_type="weekly_progress",
            email_subject=subject, status="sent",
            resend_id=response.get("id", ""),
        )
        db.add(log)
        db.commit()
        return True
    except Exception as e:
        log = models.EmailLog(
            user_id=user.id, email_type="weekly_progress",
            email_subject=subject, status="failed",
        )
        db.add(log)
        db.commit()
        print(f"Weekly email error: {e}")
        return False


def _score_row(label: str, score: int) -> str:
    bar_width = max(0, min(100, score))
    return f"""      <div style="margin-bottom:16px;">
        <table role="presentation" width="100%" cellpadding="0" cellspacing="0">
          <tr>
            <td style="font-size:14px;color:{_MUTED};font-family:{_SANS};">{label}</td>
            <td align="right" style="font-size:14px;font-weight:700;color:{_INK};font-family:{_SANS};">{score}</td>
          </tr>
        </table>
        <div style="background:{_LINE};border-radius:4px;height:5px;margin-top:6px;">
          <div style="background:{_GOLD};height:5px;border-radius:4px;width:{bar_width}%;"></div>
        </div>
      </div>
"""


def send_test_email(user: models.User, db: Session):
    """Test email — sirf verify karne ke liye"""
    frontend_url = os.getenv('FRONTEND_URL', 'https://voicecontrol.tech')
    subject = "Voice Control AI — Email System Working"

    html = f"""<!DOCTYPE html>
<html>
<body style="margin:0;padding:0;background:{_BG};font-family:{_SERIF};">
  <div style="max-width:560px;margin:0 auto;padding:0 24px 40px;">

{_brand_header()}

    <!-- GREETING -->
    <div style="padding:28px 0 8px;">
      <p style="font-size:26px;color:{_INK};line-height:1.4;margin:0 0 20px;">Hi, {_get_first_name(user.name)},</p>
    </div>

    <h1 style="font-family:{_SERIF};font-size:36px;font-weight:700;color:{_INK};margin:0 0 10px;line-height:1.15;">Email system working</h1>
    <p style="font-size:16px;color:{_MUTED};margin:0 0 24px;">This is a test email confirming that the Resend integration is working correctly for Voice Control AI.</p>

    <div style="height:1px;background:{_LINE};margin:0 0 32px;"></div>

    <p style="font-size:16px;color:{_MUTED};line-height:1.7;margin:0 0 40px;">Daily exercise emails and weekly progress reports are now ready to send.</p>

{_footer_html(frontend_url)}

  </div>
</body>
</html>
"""

    try:
        response = resend.Emails.send({
            "from": FROM_EMAIL,
            "to": user.email,
            "subject": subject,
            "html": html,
        })

        log = models.EmailLog(
            user_id=user.id,
            email_type="test",
            email_subject=subject,
            status="sent",
            resend_id=response.get("id", ""),
        )
        db.add(log)
        db.commit()
        return True

    except Exception as e:
        print(f"Test email error: {e}")
        return False

def send_welcome_email(user: models.User, db: Session):
    frontend_url = os.getenv('FRONTEND_URL', 'https://voicecontrol.tech')
    subject = "Welcome to Voice Control AI"
    html = f"""<!DOCTYPE html>
<html>
<body style="margin:0;padding:0;background:{_BG};font-family:{_SERIF};">
  <div style="max-width:560px;margin:0 auto;padding:0 24px 40px;">

{_brand_header()}

    <!-- GREETING -->
    <div style="padding:28px 0 8px;">
      <p style="font-size:26px;color:{_INK};line-height:1.4;margin:0 0 20px;">Hi, {_get_first_name(user.name)},</p>
    </div>

    <h1 style="font-family:{_SERIF};font-size:36px;font-weight:700;color:{_INK};margin:0 0 10px;line-height:1.15;">Welcome.</h1>
    <p style="font-size:16px;color:{_MUTED};margin:0 0 24px;">Your voice coaching journey starts now.</p>

    <div style="height:1px;background:{_LINE};margin:0 0 32px;"></div>

    <p style="font-size:17px;color:{_MUTED};line-height:1.75;margin:0 0 32px;">Voice Control AI analyzes your voice using acoustic analysis and gives you a personalized Authority Score — then recommends daily exercises to help you sound more confident, credible, and unignorable.</p>

    <p style="font-family:{_SERIF};font-size:22px;font-weight:700;color:{_INK};margin:0;">How it works</p>
    <p style="font-size:15px;color:{_MUTED};line-height:1.9;margin:6px 0 40px;">
      1. Record 60 seconds of speaking<br>
      2. Get your Authority Score + full analysis<br>
      3. Complete daily exercises<br>
      4. Record again weekly to track improvement
    </p>

    <a href="{_app_link(frontend_url, '/record')}"
       style="display:block;background:{_INK};color:#FFFFFF;padding:17px 32px;border-radius:10px;font-size:17px;font-weight:600;text-decoration:none;text-align:center;font-family:{_SERIF};margin-bottom:44px;">
      Start your first assessment &rarr;
    </a>

{_footer_html(frontend_url)}

  </div>
</body>
</html>"""

    try:
        response = resend.Emails.send({
            "from": FROM_EMAIL, "to": user.email,
            "subject": subject, "html": html,
        })
        log = models.EmailLog(user_id=user.id, email_type="welcome", email_subject=subject, status="sent", resend_id=response.get("id", ""))
        db.add(log); db.commit()
        return True
    except Exception as e:
        log = models.EmailLog(user_id=user.id, email_type="welcome", email_subject=subject, status="failed")
        db.add(log); db.commit()
        print(f"Welcome email error: {e}")
        return False


def send_assessment_complete_email(user: models.User, report: models.Report, db: Session):
    """Check preference before sending"""
    pref = db.query(models.EmailPreference).filter(
        models.EmailPreference.user_id == user.id
    ).first()
    if pref and not pref.assessment_complete:
        return False

    frontend_url = os.getenv('FRONTEND_URL', 'https://voicecontrol.tech')
    feedback = json.loads(report.feedback) if report.feedback else {}
    weaknesses = feedback.get("weaknesses", [])
    strengths = feedback.get("strengths", [])
    subject = f"Your Voice Assessment Results — Authority Score: {round(report.authority_score)}"

    weaknesses_html = ""
    if weaknesses:
        rows = "".join(f'<p style="color:{_RED};font-size:14px;margin:6px 0;font-family:{_SANS};">&#9888;&nbsp; {w}</p>' for w in weaknesses)
        weaknesses_html = f"""    <div style="margin:0 0 24px;">
      <p style="font-family:{_SERIF};font-size:22px;font-weight:700;color:{_INK};margin:0 0 6px;">Areas to improve</p>
      {rows}
    </div>
"""
    strengths_html = ""
    if strengths:
        rows = "".join(f'<p style="color:{_GREEN};font-size:14px;margin:6px 0;font-family:{_SANS};">&#10003;&nbsp; {s}</p>' for s in strengths)
        strengths_html = f"""    <div style="margin:0 0 24px;">
      <p style="font-family:{_SERIF};font-size:22px;font-weight:700;color:{_INK};margin:0 0 6px;">Your strengths</p>
      {rows}
    </div>
"""

    html = f"""<!DOCTYPE html>
<html>
<body style="margin:0;padding:0;background:{_BG};font-family:{_SERIF};">
  <div style="max-width:560px;margin:0 auto;padding:0 24px 40px;">

{_brand_header()}

    <!-- GREETING -->
    <div style="padding:28px 0 8px;">
      <p style="font-size:26px;color:{_INK};line-height:1.4;margin:0 0 20px;">Hi, {_get_first_name(user.name)},</p>
    </div>

    <h1 style="font-family:{_SERIF};font-size:36px;font-weight:700;color:{_INK};margin:0 0 24px;line-height:1.15;">Your assessment results</h1>

    <div style="height:1px;background:{_LINE};margin:0 0 32px;"></div>

    <!-- SCORE -->
    <div style="text-align:left;margin:0 0 36px;">
      <p style="font-size:11px;letter-spacing:0.22em;text-transform:uppercase;color:{_FAINT};font-weight:600;margin:0 0 8px;font-family:{_SANS};">AUTHORITY SCORE</p>
      <p style="font-family:{_SERIF};font-size:56px;font-weight:700;color:{_INK};margin:0;">{round(report.authority_score)}</p>
      <p style="font-size:14px;color:{_MUTED};margin:6px 0 0;">out of 100 &nbsp;&middot;&nbsp; {feedback.get('user_level', 'Developing Presence')}</p>
    </div>

    <!-- BREAKDOWN -->
    <div style="margin:0 0 32px;">
      <p style="font-size:11px;letter-spacing:0.22em;text-transform:uppercase;color:{_FAINT};font-weight:600;margin:0 0 18px;font-family:{_SANS};">SCORE BREAKDOWN</p>
      {_score_row("Confidence",  round(report.confidence_score))}
      {_score_row("Presence",    round(report.presence_score))}
      {_score_row("Leadership",  round(report.leadership_score))}
    </div>

{weaknesses_html}{strengths_html}
    <a href="{_app_link(frontend_url, '/exercises')}"
       style="display:block;background:{_INK};color:#FFFFFF;padding:17px 32px;border-radius:10px;font-size:17px;font-weight:600;text-decoration:none;text-align:center;font-family:{_SERIF};margin-bottom:44px;">
      Continue training &rarr;
    </a>

{_footer_html(frontend_url)}

  </div>
</body>
</html>"""

    try:
        response = resend.Emails.send({
            "from": FROM_EMAIL, "to": user.email,
            "subject": subject, "html": html,
        })
        log = models.EmailLog(user_id=user.id, email_type="assessment_complete", email_subject=subject, status="sent", resend_id=response.get("id", ""))
        db.add(log); db.commit()
        return True
    except Exception as e:
        log = models.EmailLog(user_id=user.id, email_type="assessment_complete", email_subject=subject, status="failed")
        db.add(log); db.commit()
        print(f"Assessment email error: {e}")
        return False


def send_missed_practice_email(user: models.User, days_missed: int, db: Session):
    """Check preference before sending"""
    pref = db.query(models.EmailPreference).filter(
        models.EmailPreference.user_id == user.id
    ).first()
    if pref and not pref.practice_reminders:
        return False

    frontend_url = os.getenv('FRONTEND_URL', 'https://voicecontrol.tech')
    subject = "Your voice misses you"
    html = f"""<!DOCTYPE html>
<html>
<body style="margin:0;padding:0;background:{_BG};font-family:{_SERIF};">
  <div style="max-width:560px;margin:0 auto;padding:0 24px 40px;">

{_brand_header()}

    <!-- GREETING -->
    <div style="padding:28px 0 8px;">
      <p style="font-size:26px;color:{_INK};line-height:1.4;margin:0 0 20px;">Hi, {_get_first_name(user.name)},</p>
    </div>

    <h1 style="font-family:{_SERIF};font-size:36px;font-weight:700;color:{_INK};margin:0 0 24px;line-height:1.15;">You haven't practiced in {days_missed} days.</h1>

    <div style="height:1px;background:{_LINE};margin:0 0 32px;"></div>

    <p style="font-size:17px;color:{_MUTED};line-height:1.75;margin:0 0 40px;">Your voice improves with consistent practice. Today's challenge takes less than 60 seconds — and it keeps your streak alive.</p>

    <a href="{_app_link(frontend_url, '/record')}"
       style="display:block;background:{_INK};color:#FFFFFF;padding:17px 32px;border-radius:10px;font-size:17px;font-weight:600;text-decoration:none;text-align:center;font-family:{_SERIF};margin-bottom:44px;">
      Start today's challenge &rarr;
    </a>

{_footer_html(frontend_url)}

  </div>
</body>
</html>"""

    try:
        response = resend.Emails.send({
            "from": FROM_EMAIL, "to": user.email,
            "subject": subject, "html": html,
        })
        log = models.EmailLog(user_id=user.id, email_type="missed_practice", email_subject=subject, status="sent", resend_id=response.get("id", ""))
        db.add(log); db.commit()
        return True
    except Exception as e:
        log = models.EmailLog(user_id=user.id, email_type="missed_practice", email_subject=subject, status="failed")
        db.add(log); db.commit()
        print(f"Missed practice email error: {e}")
        return False


def send_personal_best_email(user: models.User, personal_bests: list, db: Session):
    """Check preference before sending"""
    pref = db.query(models.EmailPreference).filter(
        models.EmailPreference.user_id == user.id
    ).first()
    if pref and not pref.achievement_emails:
        return False

    frontend_url = os.getenv('FRONTEND_URL', 'https://voicecontrol.tech')
    subject = "New Personal Best — Voice Control AI"
    bests_html = ""
    for pb in personal_bests:
        improvement = f"+{pb['improvement']}" if pb.get('improvement') else "First score!"
        bests_html += f"""      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="border:1px solid {_LINE};border-radius:10px;margin-bottom:12px;">
        <tr>
          <td style="padding:16px 20px;">
            <p style="font-size:11px;color:{_FAINT};margin:0 0 4px;text-transform:uppercase;letter-spacing:0.14em;font-family:{_SANS};">{pb['metric'].title()} Score</p>
            <p style="font-family:{_SERIF};font-size:30px;color:{_INK};margin:0;font-weight:700;">{pb['new_score']}</p>
          </td>
          <td align="right" style="padding:16px 20px;font-size:16px;color:{_GREEN};font-weight:700;font-family:{_SANS};">{improvement}</td>
        </tr>
      </table>
"""

    html = f"""<!DOCTYPE html>
<html>
<body style="margin:0;padding:0;background:{_BG};font-family:{_SERIF};">
  <div style="max-width:560px;margin:0 auto;padding:0 24px 40px;">

{_brand_header()}

    <!-- GREETING -->
    <div style="padding:28px 0 8px;">
      <p style="font-size:26px;color:{_INK};line-height:1.4;margin:0 0 20px;">Hi, {_get_first_name(user.name)},</p>
    </div>

    <h1 style="font-family:{_SERIF};font-size:36px;font-weight:700;color:{_INK};margin:0 0 10px;line-height:1.15;">New personal best!</h1>
    <p style="font-size:16px;color:{_MUTED};margin:0 0 24px;">You just set a new record.</p>

    <div style="height:1px;background:{_LINE};margin:0 0 32px;"></div>

{bests_html}
    <p style="font-size:16px;color:{_MUTED};line-height:1.7;margin:0 0 36px;">Keep building your executive voice. Every practice session moves you closer to the top.</p>

    <a href="{_app_link(frontend_url, '/dashboard')}"
       style="display:block;background:{_INK};color:#FFFFFF;padding:17px 32px;border-radius:10px;font-size:17px;font-weight:600;text-decoration:none;text-align:center;font-family:{_SERIF};margin-bottom:44px;">
      View dashboard &rarr;
    </a>

{_footer_html(frontend_url)}

  </div>
</body>
</html>"""

    try:
        response = resend.Emails.send({
            "from": FROM_EMAIL, "to": user.email,
            "subject": subject, "html": html,
        })
        log = models.EmailLog(user_id=user.id, email_type="personal_best", email_subject=subject, status="sent", resend_id=response.get("id", ""))
        db.add(log); db.commit()
        return True
    except Exception as e:
        log = models.EmailLog(user_id=user.id, email_type="personal_best", email_subject=subject, status="failed")
        db.add(log); db.commit()
        print(f"Personal best email error: {e}")
        return False

def send_monthly_report_email(user: models.User, db: Session):
    from datetime import datetime, timedelta

    # Last 30 days ka data
    thirty_days_ago = datetime.utcnow() - timedelta(days=30)

    reports = db.query(models.Report).filter(
        models.Report.user_id == user.id,
        models.Report.created_at >= thirty_days_ago
    ).order_by(models.Report.created_at.asc()).all()

    all_reports = db.query(models.Report).filter(
        models.Report.user_id == user.id
    ).order_by(models.Report.created_at.asc()).all()

    if not reports:
        return False

    total_recordings = len(reports)
    highest_score = round(max(r.authority_score for r in reports))
    avg_score = round(sum(r.authority_score for r in reports) / len(reports))
    latest = reports[-1]
    first_this_month = reports[0]
    improvement = round(latest.authority_score - first_this_month.authority_score)
    improvement_text = f"+{improvement}" if improvement >= 0 else str(improvement)
    improvement_color = _GREEN if improvement >= 0 else _RED

    latest_feedback = json.loads(latest.feedback) if latest.feedback else {}
    weaknesses = latest_feedback.get("weaknesses", [])

    # Best metric improvement
    score_improvements = {
        "Confidence": round(latest.confidence_score - first_this_month.confidence_score),
        "Presence":   round(latest.presence_score   - first_this_month.presence_score),
        "Leadership": round(latest.leadership_score  - first_this_month.leadership_score),
    }
    best_metric = max(score_improvements, key=score_improvements.get)
    best_metric_val = score_improvements[best_metric]

    frontend_url = os.getenv('FRONTEND_URL', 'https://voicecontrol.tech')
    subject = f"Your Monthly Voice Report — {datetime.utcnow().strftime('%B %Y')}"

    stat_cards = f"""      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin-bottom:12px;">
        <tr>
          <td width="49%" style="border:1px solid {_LINE};border-radius:10px;padding:18px;text-align:center;">
            <p style="font-size:11px;color:{_FAINT};text-transform:uppercase;letter-spacing:0.12em;margin:0 0 8px;font-family:{_SANS};">Total Recordings</p>
            <p style="font-family:{_SERIF};font-size:34px;color:{_INK};margin:0;font-weight:700;">{total_recordings}</p>
          </td>
          <td width="2%"></td>
          <td width="49%" style="border:1px solid {_LINE};border-radius:10px;padding:18px;text-align:center;">
            <p style="font-size:11px;color:{_FAINT};text-transform:uppercase;letter-spacing:0.12em;margin:0 0 8px;font-family:{_SANS};">Highest Score</p>
            <p style="font-family:{_SERIF};font-size:34px;color:{_GOLD};margin:0;font-weight:700;">{highest_score}</p>
          </td>
        </tr>
      </table>
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin-bottom:28px;">
        <tr>
          <td width="49%" style="border:1px solid {_LINE};border-radius:10px;padding:18px;text-align:center;">
            <p style="font-size:11px;color:{_FAINT};text-transform:uppercase;letter-spacing:0.12em;margin:0 0 8px;font-family:{_SANS};">Average Score</p>
            <p style="font-family:{_SERIF};font-size:34px;color:{_INK};margin:0;font-weight:700;">{avg_score}</p>
          </td>
          <td width="2%"></td>
          <td width="49%" style="border:1px solid {_LINE};border-radius:10px;padding:18px;text-align:center;">
            <p style="font-size:11px;color:{_FAINT};text-transform:uppercase;letter-spacing:0.12em;margin:0 0 8px;font-family:{_SANS};">Best Improvement</p>
            <p style="font-family:{_SERIF};font-size:20px;color:{_GREEN};margin:0;font-weight:700;">{best_metric}</p>
            <p style="font-size:13px;color:{_GREEN};margin:4px 0 0;font-family:{_SANS};">+{best_metric_val} points</p>
          </td>
        </tr>
      </table>
"""

    weaknesses_html = ""
    if weaknesses:
        rows = "".join(f'<p style="color:{_RED};font-size:14px;margin:6px 0;font-family:{_SANS};">&#9888;&nbsp; {w}</p>' for w in weaknesses[:2])
        weaknesses_html = f"""    <div style="margin:0 0 28px;">
      <p style="font-family:{_SERIF};font-size:22px;font-weight:700;color:{_INK};margin:0 0 6px;">Focus for next month</p>
      {rows}
    </div>
"""

    html = f"""<!DOCTYPE html>
<html>
<body style="margin:0;padding:0;background:{_BG};font-family:{_SERIF};">
  <div style="max-width:560px;margin:0 auto;padding:0 24px 40px;">

{_brand_header()}

    <!-- GREETING -->
    <div style="padding:28px 0 8px;">
      <p style="font-size:26px;color:{_INK};line-height:1.4;margin:0 0 20px;">Hi, {_get_first_name(user.name)},</p>
    </div>

    <h1 style="font-family:{_SERIF};font-size:36px;font-weight:700;color:{_INK};margin:0 0 6px;line-height:1.15;">Your monthly voice report</h1>
    <p style="font-size:15px;color:{_MUTED};margin:0 0 24px;">{datetime.utcnow().strftime('%B %Y')}</p>

    <div style="height:1px;background:{_LINE};margin:0 0 32px;"></div>

    <!-- MONTH SCORE -->
    <div style="margin:0 0 32px;">
      <p style="font-size:11px;letter-spacing:0.22em;text-transform:uppercase;color:{_FAINT};font-weight:600;margin:0 0 18px;font-family:{_SANS};">THIS MONTH'S AUTHORITY SCORE</p>
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0">
        <tr>
          <td style="text-align:left;">
            <p style="font-size:12px;color:{_FAINT};margin:0 0 4px;font-family:{_SANS};">Start of month</p>
            <p style="font-family:{_SERIF};font-size:38px;color:{_FAINT};margin:0;">{round(first_this_month.authority_score)}</p>
          </td>
          <td style="text-align:center;width:40px;color:{_MUTED};font-size:20px;">&rarr;</td>
          <td style="text-align:left;">
            <p style="font-size:12px;color:{_FAINT};margin:0 0 4px;font-family:{_SANS};">End of month</p>
            <p style="font-family:{_SERIF};font-size:38px;color:{_INK};margin:0;font-weight:700;">{round(latest.authority_score)}</p>
          </td>
          <td style="text-align:right;">
            <p style="font-family:{_SERIF};font-size:26px;color:{improvement_color};margin:0;font-weight:700;">{improvement_text}</p>
            <p style="font-size:12px;color:{improvement_color};margin:4px 0 0;font-family:{_SANS};">this month</p>
          </td>
        </tr>
      </table>
    </div>

    <div style="height:1px;background:{_LINE};margin:0 0 28px;"></div>

{stat_cards}{weaknesses_html}
    <a href="{_app_link(frontend_url, '/record')}"
       style="display:block;background:{_INK};color:#FFFFFF;padding:17px 32px;border-radius:10px;font-size:17px;font-weight:600;text-decoration:none;text-align:center;font-family:{_SERIF};margin-bottom:44px;">
      Start next month strong &rarr;
    </a>

{_footer_html(frontend_url)}

  </div>
</body>
</html>"""

    try:
        response = resend.Emails.send({
            "from": FROM_EMAIL, "to": user.email,
            "subject": subject, "html": html,
        })
        log = models.EmailLog(
            user_id=user.id,
            email_type="monthly_report",
            email_subject=subject,
            status="sent",
            resend_id=response.get("id", "")
        )
        db.add(log); db.commit()
        return True
    except Exception as e:
        log = models.EmailLog(
            user_id=user.id,
            email_type="monthly_report",
            email_subject=subject,
            status="failed"
        )
        db.add(log); db.commit()
        print(f"Monthly report email error: {e}")
        return False

def send_exercise_recommendation_email(user: models.User, db: Session):
    """
    Exercise recommendation email — based on latest report weakest score.
    Sent 3 times/day: 8 AM, 12 PM, 6 PM scheduler se.
    """
    pref = db.query(models.EmailPreference).filter(
        models.EmailPreference.user_id == user.id
    ).first()
    if pref and not pref.assessment_complete:
        return False

    latest_report = db.query(models.Report).filter(
        models.Report.user_id == user.id
    ).order_by(models.Report.created_at.desc()).first()

    if not latest_report:
        return False

    scores = {
        "pause_control":  latest_report.pause_score,
        "strong_endings": latest_report.ending_score,
        "pitch_movement": latest_report.pitch_score,
        "pace_control":   latest_report.pace_score,
    }
    weakest_category = min(scores, key=scores.get)
    weakest_score = round(scores[weakest_category])
    all_scores = {k: round(v) for k, v in scores.items()}

    exercise = db.query(models.Exercise).filter(
        models.Exercise.category == weakest_category
    ).first()

    if not exercise:
        return False

    category_label = CATEGORY_LABELS.get(weakest_category, weakest_category)
    authority_score = round(latest_report.authority_score)
    frontend_url = os.getenv("FRONTEND_URL", "https://voicecontrol.tech")
    exercises_url = _app_link(frontend_url, f"/exercises?category={weakest_category}")

    # Detailed why + how per category
    CATEGORY_DETAIL = {
        "pause_control": {
            "why": f"Your Pause Control score is {weakest_score}/100. This means you are not pausing long enough between ideas — making your speech sound rushed and less authoritative.",
            "how": "Before your most important point, stop completely. Count silently: one... two... then continue. This pause signals confidence to your listener.",
            "steps": [
                "Read your practice sentence once at your normal pace.",
                "Read it again — pause 2 full seconds before the key word.",
                "Record yourself on the third attempt.",
                "Listen back and check: did you actually pause?",
            ],
            "tip": "Professional speakers use silence as a tool. The pause is not empty — it creates anticipation."
        },
        "strong_endings": {
            "why": f"Your Strong Endings score is {weakest_score}/100. Your sentences are ending with a rising pitch — this sounds uncertain and undermines your authority.",
            "how": "At the end of every statement, consciously drop your pitch downward. Think of it as placing a full stop with your voice.",
            "steps": [
                "Say a sentence and notice if your voice rises at the end.",
                "Repeat the same sentence and deliberately lower your pitch on the last word.",
                "Record yourself saying 3 statements with strong downward endings.",
                "Listen back — does each sentence end with confidence?",
            ],
            "tip": "A rising ending turns a statement into a question. Drop your pitch and own your words."
        },
        "pitch_movement": {
            "why": f"Your Pitch Movement score is {weakest_score}/100. Your voice is staying at one level — this sounds flat and monotone, making it harder for listeners to stay engaged.",
            "how": "Identify the most important word in each sentence and raise your pitch on that word only. Let everything else stay lower.",
            "steps": [
                "Read your practice sentence in a completely flat tone.",
                "Now identify the ONE most important word.",
                "Read it again — raise your pitch on that word only.",
                "Record yourself and compare both attempts.",
            ],
            "tip": "Pitch variation is not about being dramatic. One intentional raise per sentence is enough."
        },
        "pace_control": {
            "why": f"Your Pace Control score is {weakest_score}/100. You are speaking outside the 130-160 WPM range — either too fast (losing the listener) or too slow (losing their attention).",
            "how": "Record 60 seconds of natural speech and count the words. Aim for 130-160 words. If you are over, slow down by pausing between sentences.",
            "steps": [
                "Read your practice sentence at your normal pace.",
                "Count the words and estimate your speed.",
                "Adjust: if too fast, add a breath after each sentence.",
                "Record the final attempt at your target pace.",
            ],
            "tip": "Slow is not the same as boring. A controlled pace gives your words weight."
        },
    }

    detail = CATEGORY_DETAIL.get(weakest_category, {
        "why": f"Your {category_label} score is {weakest_score}/100 — this is your current development area.",
        "how": exercise.instruction,
        "steps": ["Practice the exercise", "Record yourself", "Listen back", "Repeat"],
        "tip": "Consistent practice is the only path to improvement."
    })

    steps_html = "".join([
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin-bottom:12px;">'
        f'<tr><td width="30" valign="top"><span style="border:1.5px solid {_INK};color:{_INK};width:22px;height:22px;border-radius:50%;display:inline-block;text-align:center;line-height:22px;font-size:11px;font-weight:700;font-family:{_SANS};">{i+1}</span></td>'
        f'<td style="font-size:14px;color:{_MUTED};line-height:1.6;font-family:{_SERIF};padding-left:10px;">{step}</td></tr></table>'
        for i, step in enumerate(detail["steps"])
    ])

    scores_html = "".join([
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="border-bottom:1px solid {_LINE};">'
        f'<tr><td style="padding:9px 0;font-size:13px;color:{_MUTED};font-family:{_SANS};">{CATEGORY_LABELS.get(k, k)}</td>'
        f'<td align="right" style="padding:9px 0;font-size:14px;font-weight:700;color:{_RED if k == weakest_category else _GREEN if v >= 70 else _GOLD};font-family:{_SANS};">{v}/100{" &larr; Focus here" if k == weakest_category else ""}</td></tr></table>'
        for k, v in all_scores.items()
    ])

    subject = f"AI Voice Coach — Your {category_label} needs work ({weakest_score}/100)"

    html = f"""<!DOCTYPE html>
<html>
<body style="margin:0;padding:0;background:{_BG};font-family:{_SERIF};">
  <div style="max-width:580px;margin:0 auto;padding:0 24px 40px;">

{_brand_header()}

    <!-- GREETING -->
    <div style="padding:28px 0 8px;">
      <p style="font-size:26px;color:{_INK};line-height:1.4;margin:0 0 20px;">Hi, {_get_first_name(user.name)},</p>
    </div>

    <h1 style="font-family:{_SERIF};font-size:36px;font-weight:700;color:{_INK};margin:0 0 10px;line-height:1.15;">Your AI voice coach</h1>
    <p style="font-size:15px;color:{_MUTED};margin:0 0 24px;">Personalized training based on your voice data</p>

    <div style="height:1px;background:{_LINE};margin:0 0 28px;"></div>

    <!-- AUTHORITY SCORE -->
    <p style="font-size:16px;color:{_MUTED};line-height:1.7;margin:0 0 28px;">Your current Authority Score is <strong style="color:{_INK};">{authority_score}/100</strong>. Your AI Voice Coach has identified your biggest area to work on today.</p>

    <!-- SCORES -->
    <div style="margin:0 0 28px;">
      <p style="font-size:11px;letter-spacing:0.22em;text-transform:uppercase;color:{_FAINT};font-weight:600;margin:0 0 10px;font-family:{_SANS};">YOUR CURRENT SCORES</p>
      {scores_html}
    </div>

    <!-- WHY -->
    <div style="margin:0 0 28px;">
      <p style="font-family:{_SERIF};font-size:22px;font-weight:700;color:{_INK};margin:0 0 8px;">Why this needs attention</p>
      <p style="font-size:15px;color:{_MUTED};line-height:1.7;margin:0;">{detail["why"]}</p>
    </div>

    <!-- EXERCISE -->
    <div style="margin:0 0 28px;">
      <p style="font-size:11px;letter-spacing:0.22em;text-transform:uppercase;color:{_FAINT};font-weight:600;margin:0 0 8px;font-family:{_SANS};">TODAY'S EXERCISE &nbsp;&middot;&nbsp; {category_label.upper()}</p>
      <p style="font-family:{_SERIF};font-size:24px;font-weight:700;color:{_INK};margin:0 0 10px;">{exercise.title}</p>
      <p style="font-size:15px;color:{_MUTED};line-height:1.7;margin:0 0 16px;">{detail["how"]}</p>
      <p style="font-family:{_SERIF};font-size:18px;font-style:italic;color:{_INK};line-height:1.5;margin:0;">&ldquo;{exercise.practice_template}&rdquo;</p>
    </div>

    <!-- STEPS -->
    <div style="margin:0 0 28px;">
      <p style="font-family:{_SERIF};font-size:22px;font-weight:700;color:{_INK};margin:0 0 14px;">How to practice — step by step</p>
      {steps_html}
    </div>

    <!-- TIP -->
    <div style="border:1px solid {_LINE};border-radius:10px;padding:16px 20px;margin:0 0 32px;">
      <p style="font-size:13px;color:{_MUTED};line-height:1.6;margin:0;"><strong style="color:{_INK};">Coach tip:</strong> {detail["tip"]}</p>
    </div>

    <!-- CTA -->
    <a href="{exercises_url}"
       style="display:block;background:{_INK};color:#FFFFFF;padding:17px 32px;border-radius:10px;font-size:17px;font-weight:600;text-decoration:none;text-align:center;font-family:{_SERIF};margin-bottom:12px;">
      Practice this exercise now &rarr;
    </a>
    <a href="{_app_link(frontend_url, '/record')}"
       style="display:block;border:1.5px solid {_INK};color:{_INK};padding:14px 28px;border-radius:10px;font-size:14px;font-weight:600;text-decoration:none;text-align:center;font-family:{_SANS};margin-bottom:44px;">
      Record a new assessment
    </a>

{_footer_html(frontend_url)}

  </div>
</body>
</html>"""

    try:
        response = resend.Emails.send({
            "from": FROM_EMAIL, "to": user.email,
            "subject": subject, "html": html,
        })
        log = models.EmailLog(
            user_id=user.id, email_type="exercise_recommendation",
            email_subject=subject, status="sent",
            resend_id=response.get("id", "")
        )
        db.add(log); db.commit()
        return True
    except Exception as e:
        log = models.EmailLog(
            user_id=user.id, email_type="exercise_recommendation",
            email_subject=subject, status="failed"
        )
        db.add(log); db.commit()
        print(f"Exercise recommendation email error: {e}")
        return False


# ════════════════════════════════════════════════════════════
# DAILY COACH EMAIL — Single email per day
# ════════════════════════════════════════════════════════════

FOCUS_ROTATION = [
    "confidence", "pace", "pausing", "emphasis", "articulation",
    "clarity", "sentence_endings", "pressure", "presentations",
    "interviews", "leadership", "storytelling", "persuasion",
    "difficult_conversations", "networking", "disagreement",
]

FOCUS_LABELS = {
    "confidence": "Confidence",
    "pace": "Pace Control",
    "pausing": "Intentional Pausing",
    "emphasis": "Emphasis & Stress",
    "articulation": "Articulation",
    "clarity": "Clarity",
    "sentence_endings": "Sentence Endings",
    "pressure": "Speaking Under Pressure",
    "presentations": "Presentations",
    "interviews": "Interview Skills",
    "leadership": "Leadership Voice",
    "storytelling": "Storytelling",
    "persuasion": "Persuasion",
    "difficult_conversations": "Difficult Conversations",
    "networking": "Networking",
    "disagreement": "Expressing Disagreement",
}


def _get_today_focus(user_id: int, db: Session) -> str:
    """Rotate focus areas — check StudentMemory for next_focus first"""
    # Check if Rina has a recommendation
    memory = db.query(models.StudentMemory).filter(
        models.StudentMemory.user_id == user_id
    ).first()
    if memory and memory.next_focus:
        for key, label in FOCUS_LABELS.items():
            if key in memory.next_focus.lower() or label.lower() in memory.next_focus.lower():
                return key

    # Fallback: rotate
    recent_logs = db.query(models.EmailLog).filter(
        models.EmailLog.user_id == user_id,
        models.EmailLog.email_type == "daily_coach"
    ).order_by(models.EmailLog.sent_at.desc()).limit(16).all()

    used = []
    for log in recent_logs:
        try:
            subj = log.email_subject or ""
            for focus in FOCUS_ROTATION:
                if FOCUS_LABELS[focus].lower() in subj.lower():
                    used.append(focus)
                    break
        except:
            pass

    for focus in FOCUS_ROTATION:
        if focus not in used:
            return focus
    return FOCUS_ROTATION[len(recent_logs) % len(FOCUS_ROTATION)]


def _get_session_memory(user_id: int, db: Session) -> dict:
    """Get recent session summaries and memory for email context"""
    memory = db.query(models.StudentMemory).filter(
        models.StudentMemory.user_id == user_id
    ).first()

    recent = db.query(models.SessionSummary).filter(
        models.SessionSummary.user_id == user_id
    ).order_by(models.SessionSummary.created_at.desc()).limit(3).all()

    return {
        "current_focus": memory.current_focus if memory else None,
        "next_focus": memory.next_focus if memory else None,
        "rina_observation": memory.rina_observation if memory else None,
        "strongest_improvement": memory.strongest_improvement if memory else None,
        "recent_sessions": [
            {
                "date": s.session_date,
                "focus": s.focus,
                "improvement": s.improvement,
                "problem": s.problem,
                "next": s.next_session,
            }
            for s in recent
        ] if recent else [],
    }


def _generate_ai_subject(user_context: dict, session_memory: dict, focus: str, sentence: str = "") -> str:
    """Generate AI subject line based on student memory — like Rina wrote it"""
    try:
        from openai import OpenAI
        client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))

        focus_label = FOCUS_LABELS.get(focus, focus)
        recent = session_memory.get("recent_sessions", [])
        last_session = recent[0] if recent else None

        memory_context = ""
        if last_session:
            memory_context = f"Last session: focused on {last_session.get('focus', '')}, improvement: {last_session.get('improvement', 'None')}. Next recommended: {last_session.get('next', '')}."
        if session_memory.get("rina_observation"):
            memory_context += f" Rina noticed: {session_memory['rina_observation']}."

        first_name = _get_first_name(user_context["name"])

        prompt = f"""You are Rina, a personal AI voice coach. Write ONE email subject line for today's coaching email.

Today's exercise sentence: {sentence if sentence else "one powerful sentence for the user to practice"}
Today's focus: {focus_label}
Student name: {first_name}
Student goal: {user_context["goal"]}
{memory_context}

The subject line should make the reader immediately curious or want to act.
It should feel intelligent, specific, and practical — not motivational or generic.

Rules:
- 4 to 8 words total
- DO NOT always use the student's name — vary it naturally
- When you DO use the name, put it at the start: "{first_name},"
- Connect to the actual exercise or voice benefit
- Sound like a real coach, not an email campaign
- No exclamation marks
- Never use: "journey", "believe", "empower", "transform", "daily practice", "Voice Control AI"

Examples of the RIGHT tone (vary these styles):
Say this once. Hear the difference.
Your 3-minute confidence reset
One sentence. More authority.
Try this before your next meeting
Can you say this without sounding unsure?
Today's voice challenge: sound certain
Stop rushing this sentence
Make them listen to this sentence
This pause will change how you sound
Say this like you mean it
{first_name}, try this before your next meeting
{first_name}, can you say this with authority?
{first_name}, one sentence. More impact.

Return ONLY the subject line. No quotes. No explanation."""

        response = client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[{"role": "user", "content": prompt}],
            temperature=0.9,
            max_tokens=50,
        )
        subject = response.choices[0].message.content.strip().strip('"').strip("'")
        return subject

    except Exception as e:
        print(f"Subject generation error: {e}")
        first_name = _get_first_name(user_context["name"])
        import random
        fallbacks = [
            f"{first_name}, I noticed something in your voice",
            f"{first_name}, one change for a stronger voice",
            f"{first_name}, your voice challenge is ready",
            f"{first_name}, let's work on this today",
            f"{first_name}, can you make this sentence land?",
        ]
        return random.choice(fallbacks)


def _generate_daily_content(user_context: dict, focus: str, session_memory: dict) -> dict:
    """Generate fresh daily coaching content via OpenAI with memory"""
    try:
        from openai import OpenAI
        client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))

        focus_label = FOCUS_LABELS.get(focus, focus)
        days_inactive = user_context.get("days_inactive", 0)
        recent = session_memory.get("recent_sessions", [])
        last_session = recent[0] if recent else None

        inactive_note = ""
        if days_inactive >= 3:
            inactive_note = f"The user has been inactive for {days_inactive} days. Be warm and welcoming, not pressuring."

        memory_note = ""
        if last_session:
            memory_note = f"Last session: {last_session.get('focus', '')} — improvement: {last_session.get('improvement', 'None')}. Recommended next: {last_session.get('next', '')}."
        if session_memory.get("rina_observation"):
            memory_note += f" Rina noticed: {session_memory['rina_observation']}."

        prompt = f"""You are Rina, a warm and intelligent AI voice coach sending a personal daily coaching email.

Today's training focus: {focus_label}
User name: {user_context["name"]}
User goal: {user_context["goal"]}
{memory_note}
{inactive_note}

Generate a fresh, personal daily coaching email. Return ONLY valid JSON:
{{
  "opening": "2-3 sentences max. Natural, warm, personal. If there is session memory, reference something real naturally — like a real coach would. Never say 'I remember everything'. Say things like 'Last time we worked on...' Never invent progress.",
  "sentence": "One powerful natural English sentence for a real situation. Must demonstrate today's focus: {focus_label}. Max 15 words.",
  "listen_instruction": "One sentence. Tell them what to notice. Focus on {focus_label}.",
  "shadow_instruction": "One sentence. How to shadow this sentence.",
  "speak_instruction": "One sentence. Encourage them to make it theirs.",
  "closing": "One warm short sentence. Real, not generic.",
  "sign_off": "See you tomorrow — [something brief and specific about tomorrow based on coaching plan]."
}}

Rules:
- Sound personal and human, not automated
- Never use 'boundaries', 'journey', 'empower', 'transform'
- Keep opening under 50 words
- The sentence must be something a real professional would say naturally"""

        response = client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[{"role": "user", "content": prompt}],
            temperature=0.85,
            max_tokens=500,
        )

        raw = response.choices[0].message.content.strip()
        if raw.startswith("```"):
            raw = raw.split("```")[1]
            if raw.startswith("json"):
                raw = raw[4:]
        return json.loads(raw.strip())

    except Exception as e:
        print(f"Daily content generation error: {e}")
        return {
            "opening": f"Hi {_get_first_name(user_context["name"])}, today we focus on {FOCUS_LABELS.get(focus, focus)}. One sentence. One practice.",
            "sentence": "There is one point I would like you to remember.",
            "listen_instruction": "Notice the calm pace and the intentional pause.",
            "shadow_instruction": "Speak along with the model. Match the rhythm exactly.",
            "speak_instruction": "Now say it yourself. Make the sentence yours.",
            "closing": "Take this into one real conversation today.",
            "sign_off": "See you tomorrow — we will build something new.",
        }


def _generate_audio_url(sentence: str, user_id: int) -> str:
    """Generate model audio via OpenAI TTS and upload to S3"""
    try:
        import boto3, uuid
        from openai import OpenAI

        client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
        response = client.audio.speech.create(
            model="tts-1",
            voice="nova",
            input=sentence,
            speed=0.92,
        )

        audio_bytes = response.content
        s3 = boto3.client("s3",
            aws_access_key_id=os.getenv("AWS_ACCESS_KEY_ID"),
            aws_secret_access_key=os.getenv("AWS_SECRET_ACCESS_KEY"),
            region_name="eu-north-1",
        )
        bucket = os.getenv("AWS_BUCKET_NAME")
        key = f"daily-audio/{uuid.uuid4()}.mp3"
        s3.put_object(Bucket=bucket, Key=key, Body=audio_bytes, ContentType="audio/mpeg")
        return f"https://{bucket}.s3.eu-north-1.amazonaws.com/{key}"

    except Exception as e:
        print(f"Audio generation error: {e}")
        return None


def _build_user_context(user: models.User, db: Session) -> dict:
    latest = db.query(models.Report).filter(
        models.Report.user_id == user.id
    ).order_by(models.Report.created_at.desc()).first()

    from datetime import date
    last_log = db.query(models.StreakLog).filter(
        models.StreakLog.user_id == user.id
    ).order_by(models.StreakLog.activity_date.desc()).first()

    days_inactive = 0
    if last_log:
        last_date = date.fromisoformat(last_log.activity_date)
        days_inactive = (date.today() - last_date).days

    profile = db.query(models.UserProfile).filter(
        models.UserProfile.user_id == user.id
    ).first()

    goal = "improving speaking confidence"
    if profile and profile.goals:
        try:
            goals = json.loads(profile.goals)
            if goals:
                goal = goals[0]
        except:
            goal = str(profile.goals)[:50]

    return {
        "name": user.name.strip() if user.name else "User",
        "goal": goal,
        "days_inactive": days_inactive,
    }


def _generate_secure_token(user_id: int) -> str:
    try:
        import jwt as pyjwt
        from datetime import datetime, timedelta
        payload = {
            "user_id": user_id,
            "exp": datetime.utcnow() + timedelta(days=7),
        }
        return pyjwt.encode(payload, os.getenv("SECRET_KEY", "secret"), algorithm="HS256")
    except:
        return str(user_id)


def send_daily_coach_email(user: models.User, db: Session) -> bool:
    """Single daily coaching email — premium, personal, clean."""
    pref = db.query(models.EmailPreference).filter(
        models.EmailPreference.user_id == user.id
    ).first()
    if pref and not pref.assessment_complete:
        return False

    latest = db.query(models.Report).filter(
        models.Report.user_id == user.id
    ).order_by(models.Report.created_at.desc()).first()
    if not latest:
        return False

    ctx = _build_user_context(user, db)
    session_memory = _get_session_memory(user.id, db)
    focus = _get_today_focus(user.id, db)

    # Generate content with memory
    content_data = _generate_daily_content(ctx, focus, session_memory)
    sentence = content_data.get("sentence", "There is one point I would like you to remember.")

    # AI generated subject line
    subject = _generate_ai_subject(ctx, session_memory, focus, sentence=sentence)

    # Generate audio
    audio_url = _generate_audio_url(sentence, user.id)

    # Deep links
    frontend_url = os.getenv("FRONTEND_URL", "https://voicecontrol.tech")
    # Listen pill + "Open today's practice" -> login first, then Today's Practice section
    today_url = _today_practice_link(frontend_url, sentence=sentence, audio_url=audio_url or "", focus=focus)
    coach_url = today_url
    listen_url = today_url

    first_name = _get_first_name(user.name)
    focus_label = FOCUS_LABELS.get(focus, focus)

    # --- EMAIL DESIGN (matches reference image) ---
    html = f"""<!DOCTYPE html>
<html>
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
</head>
<body style="margin:0;padding:0;background:{_BG};font-family:{_SERIF};">
<div style="max-width:560px;margin:0 auto;padding:0 24px 40px;">

{_brand_header()}

  <!-- GREETING -->
  <div style="padding:28px 0 8px;">
    <p style="font-size:26px;color:{_INK};line-height:1.4;margin:0 0 20px;">Hi, {first_name},</p>
  </div>

  <!-- HEADLINE -->
  <h1 style="font-family:{_SERIF};font-size:36px;font-weight:700;color:{_INK};margin:0 0 10px;line-height:1.15;">Today's 5-minute practice</h1>
  <p style="font-family:{_SERIF};font-size:16px;color:{_MUTED};margin:0 0 20px;">{content_data.get("opening", "")}</p>

  <!-- DIVIDER -->
  <div style="height:1px;background:{_LINE};margin:0 0 32px;"></div>

  <!-- SENTENCE LABEL -->
  <p style="font-size:11px;letter-spacing:0.22em;text-transform:uppercase;color:{_FAINT};font-weight:600;margin:0 0 20px;font-family:{_SANS};">YOUR SENTENCE FOR TODAY &nbsp;&middot;&nbsp; {focus_label.upper()}</p>

  <!-- THE SENTENCE -->
  <p style="font-family:{_SERIF};font-size:24px;font-style:italic;color:{_INK};line-height:1.5;margin:0 0 32px;">&ldquo;{sentence}&rdquo;</p>

  <!-- LISTEN PILL -->
  <div style="margin:0 0 36px;">
    <a href="{listen_url}"
       style="display:inline-block;border:1.5px solid {_INK};color:{_INK};padding:11px 26px;border-radius:30px;font-size:14px;font-weight:600;text-decoration:none;font-family:{_SANS};">
      &#9654;&nbsp;&nbsp;Listen to Rina&nbsp;&nbsp;&middot;&nbsp;&nbsp;0:20
    </a>
  </div>

  <!-- DIVIDER -->
  <div style="height:1px;background:{_LINE};margin:0 0 32px;"></div>

  <!-- LISTEN -->
  <p style="font-family:{_SERIF};font-size:22px;font-weight:700;color:{_INK};margin:0;">Listen</p>
  <p style="font-size:15px;color:{_MUTED};margin:6px 0 28px;">{content_data.get("listen_instruction", "")}</p>

  <!-- SHADOW -->
  <p style="font-family:{_SERIF};font-size:22px;font-weight:700;color:{_INK};margin:0;">Repeat aloud</p>
  <p style="font-size:15px;color:{_MUTED};margin:6px 0 28px;">{content_data.get("shadow_instruction", "")}</p>

  <!-- SPEAK -->
  <p style="font-family:{_SERIF};font-size:22px;font-weight:700;color:{_INK};margin:0;">Try your own answer</p>
  <p style="font-size:15px;color:{_MUTED};margin:6px 0 40px;">{content_data.get("speak_instruction", "")}</p>

  <!-- MAIN CTA -->
  <a href="{coach_url}"
     style="display:block;background:{_INK};color:#FFFFFF;padding:17px 32px;border-radius:10px;font-size:17px;font-weight:600;text-decoration:none;text-align:center;font-family:{_SERIF};margin-bottom:40px;">
    Open today's practice &rarr;
  </a>

  <!-- DIVIDER -->
  <div style="height:1px;background:{_LINE};margin:0 0 32px;"></div>

  <!-- CLOSING -->
  <p style="font-size:16px;color:{_MUTED};line-height:1.7;margin:0 0 24px;">{content_data.get("closing", "Take this into one real conversation today.")}</p>
  <p style="font-size:15px;color:{_FAINT};margin:0 0 28px;">{content_data.get("sign_off", "See you tomorrow.")}</p>

{_footer_html(frontend_url)}

</div>
</body>
</html>"""
    # --- EMAIL DESIGN END ---

    try:
        response = resend.Emails.send({
            "from": FROM_EMAIL,
            "to": user.email,
            "subject": subject,
            "html": html,
        })
        db.add(models.EmailLog(
            user_id=user.id,
            email_type="daily_coach",
            email_subject=subject,
            status="sent",
            resend_id=response.get("id", "")
        ))
        db.commit()
        return True
    except Exception as e:
        db.add(models.EmailLog(
            user_id=user.id,
            email_type="daily_coach",
            email_subject=subject,
            status="failed"
        ))
        db.commit()
        print(f"Daily coach email error: {e}")
        return False


RINA_LESSONS_META = {
    1: ("Magnetic Presence", "Make an impression before you finish your first sentence.", "Have you ever wondered why some men naturally attract attention when they enter a room? It is not necessarily because they are handsome, wealthy or successful. Their appearance, movements, posture and voice communicate confidence before they reveal anything about themselves."),
    2: ("Look Good. Smell Good. Sound Good.", "Create an attractive presence that engages the senses.", "Imagine a man wearing expensive clothes and a sophisticated fragrance. Everything about his appearance communicates confidence."),
    3: ("The Voice of a Confident Man", "Sound like a man who knows what he wants.", "Have you ever noticed how some men communicate confidence without speaking loudly or trying to dominate a conversation? Their secret is often in the way they breathe, control their speaking tempo and use their intonation."),
    4: ("The Power of Silence", "Sometimes, the most powerful part of a conversation is what happens between the words.", "When a man feels nervous around a woman he likes, he may speak too quickly, fill every silence and rush from one subject to another. But silence does not have to be uncomfortable."),
    5: ("The Art of Complimenting a Woman", "Make her feel that you notice something special about her.", "A woman may receive many compliments about her appearance, but a thoughtful compliment about her personality, intelligence, creativity or sense of humour can be particularly memorable. The secret is to notice something genuine about her rather than simply repeating familiar romantic phrases."),
    6: ("The Art of Flirting", "Turn an ordinary conversation into an exciting romantic encounter.", "Have you ever wondered why some men can say something completely ordinary and make a woman smile? The secret is often not in their words but in their intonation. The same sentence can sound serious, boring, humorous or flirtatious depending on how you pronounce it."),
    7: ("Creating Emotional Connection", "Become the man she genuinely enjoys talking to.", "Physical attraction may create initial interest, but emotional connection can make someone want to spend more time with you. A man who knows how to listen, ask interesting questions and share his own experiences can transform an ordinary conversation into something meaningful."),
    8: ("The Voice of Romantic Desire", "Learn to express attraction without losing your confidence.", "Have you ever noticed how someone’s voice changes when they speak to a person they are attracted to? Their tempo may become slower, their timbre warmer and their pauses more meaningful. The emotional quality of the voice can transform an ordinary sentence into an intimate expression of attraction."),
    9: ("Becoming Your Own Irresistible Man", "Don’t imitate another man. Become the most attractive version of yourself.", "Throughout this programme, you have learned how your appearance, body language, vocal timbre, pitch, pauses and emotional expression influence the impression you create. But becoming an attractive man is not about performing a collection of techniques."),
}


def _rina_thumb(frontend_url: str, lesson_id: int) -> str:
    return f"{frontend_url}/images/lessons/{lesson_id}.jpg"


def _rina_shell(frontend_url: str, inner: str) -> str:
    return f"""<!DOCTYPE html>
<html>
<body style="margin:0;padding:0;background:{_BG};font-family:{_SERIF};">
  <div style="max-width:560px;margin:0 auto;padding:0 24px 40px;">

{_brand_header()}

{inner}

{_footer_html(frontend_url)}

  </div>
</body>
</html>"""


def _rina_button(href: str, label: str, dark: bool = True) -> str:
    bg, fg, border = (_INK, "#FFFFFF", _INK) if dark else ("transparent", _INK, _INK)
    return (f'<a href="{href}" style="display:block;background:{bg};color:{fg};border:1px solid {border};padding:17px 32px;'
            f'border-radius:10px;font-size:17px;font-weight:600;text-decoration:none;text-align:center;font-family:{_SERIF};'
            f'margin-bottom:16px;">{label}</a>')


def _rina_send(user: models.User, db: Session, email_type: str, subject: str, html: str) -> bool:
    try:
        response = resend.Emails.send({"from": FROM_EMAIL, "to": user.email, "subject": subject, "html": html})
        db.add(models.EmailLog(user_id=user.id, email_type=email_type, email_subject=subject,
                               status="sent", resend_id=response.get("id", "")))
        db.commit()
        return True
    except Exception as e:
        db.add(models.EmailLog(user_id=user.id, email_type=email_type, email_subject=subject, status="failed"))
        db.commit()
        print(f"Rina email error ({email_type}): {e}")
        return False


def send_rina_lesson_email(user: models.User, lesson_id: int, db: Session, completed: bool = False) -> bool:
    """Lesson N email: number + title, thumbnail, short intro, button, Rina invitation, teaser of the next lesson.
    If the lesson is already completed the email adapts (review / move on) instead of repeating the invitation."""
    frontend_url = os.getenv("FRONTEND_URL", "https://voicecontrol.tech")
    title, tagline, intro = RINA_LESSONS_META[lesson_id]
    nxt = RINA_LESSONS_META.get(lesson_id + 1)
    link = _app_link(frontend_url, "/rina-course")
    name = _get_first_name(user.name)

    if completed:
        subject = f"Lesson {lesson_id} is already complete. Well done."
        heading = "You're ahead of schedule."
        lead = f"You have already completed Lesson {lesson_id}: {title}. There is nothing you need to do today except keep the momentum."
        body = (f'<p style="font-size:16px;color:{_MUTED};line-height:1.75;margin:0 0 28px;">Want to revisit it? You can watch the film again and practise the exercises whenever you like.</p>')
        button = _rina_button(link, "Continue my programme &rarr;")
        rina_box = ""
    else:
        subject = f"Lesson {lesson_id}: {title}"
        heading = f"Lesson {lesson_id}. {title}"
        lead = tagline
        body = (f'<p style="font-size:17px;color:{_MUTED};line-height:1.75;margin:0 0 28px;">{intro}</p>')
        button = _rina_button(link, f"Start Lesson {lesson_id} &rarr;")
        rina_box = f"""<div style="background:#FFFFFF;border:1px solid {_LINE};border-radius:12px;padding:20px 22px;margin:0 0 32px;">
      <p style="font-size:11px;letter-spacing:0.18em;text-transform:uppercase;color:{_GOLD};font-weight:600;margin:0 0 8px;font-family:{_SANS};">Practise with Rina</p>
      <p style="font-size:16px;color:{_INK};line-height:1.65;margin:0;">After the lesson, Rina is waiting to practise it with you live and give you personal feedback.</p>
    </div>"""

    teaser = ""
    if nxt:
        teaser = f"""<div style="border-top:1px solid {_LINE};padding:24px 0 8px;">
      <p style="font-size:11px;letter-spacing:0.18em;text-transform:uppercase;color:{_FAINT};font-weight:600;margin:0 0 6px;font-family:{_SANS};">Coming next</p>
      <p style="font-family:{_SERIF};font-size:19px;font-weight:700;color:{_INK};margin:0 0 4px;">Lesson {lesson_id + 1}. {nxt[0]}</p>
      <p style="font-size:15px;color:{_MUTED};line-height:1.6;margin:0;">{nxt[1]}</p>
    </div>"""

    inner = f"""    <div style="padding:28px 0 8px;">
      <p style="font-size:26px;color:{_INK};line-height:1.4;margin:0 0 20px;">Hi, {name},</p>
    </div>
    <img src="{_rina_thumb(frontend_url, lesson_id)}" alt="Lesson {lesson_id}" width="512" style="width:100%;max-width:512px;border-radius:12px;display:block;margin:0 0 24px;">
    <h1 style="font-family:{_SERIF};font-size:32px;font-weight:700;color:{_INK};margin:0 0 10px;line-height:1.2;">{heading}</h1>
    <p style="font-size:16px;color:{_MUTED};margin:0 0 24px;">{lead}</p>
    <div style="height:1px;background:{_LINE};margin:0 0 28px;"></div>
    {body}
    {rina_box}
    {button}
    {teaser}"""
    return _rina_send(user, db, f"rina_lesson_{lesson_id}", subject, _rina_shell(frontend_url, inner))


def send_rina_intro_upsell_email(user: models.User, db: Session, hours_left: int = 6) -> bool:
    """Sent shortly before the intro access expires. Wording is price-neutral on purpose (pricing is configurable)."""
    frontend_url = os.getenv("FRONTEND_URL", "https://voicecontrol.tech")
    subject = f"Your access to Rina ends in about {hours_left} hours"
    inner = f"""    <div style="padding:28px 0 8px;">
      <p style="font-size:26px;color:{_INK};line-height:1.4;margin:0 0 20px;">Hi, {_get_first_name(user.name)},</p>
    </div>
    <h1 style="font-family:{_SERIF};font-size:32px;font-weight:700;color:{_INK};margin:0 0 10px;line-height:1.2;">Don't stop at Lesson 1.</h1>
    <p style="font-size:16px;color:{_MUTED};margin:0 0 24px;">Your introductory access ends in about {hours_left} hours.</p>
    <div style="height:1px;background:{_LINE};margin:0 0 28px;"></div>
    <p style="font-size:17px;color:{_MUTED};line-height:1.75;margin:0 0 20px;">Lesson 1 showed you how a first impression is built. The complete programme takes you the rest of the way:</p>
    <p style="font-size:15px;color:{_MUTED};line-height:1.9;margin:0 0 32px;">
      &bull; Nine cinematic lessons, from presence to romantic expression<br>
      &bull; A guided live session with Rina for every lesson<br>
      &bull; Personal feedback and a final report on how far you have come
    </p>
    {_rina_button(_app_link(frontend_url, "/rina-course"), "Unlock the complete programme &rarr;")}"""
    return _rina_send(user, db, "rina_intro_upsell", subject, _rina_shell(frontend_url, inner))


def send_rina_upgrade_invite(user: models.User, db: Session) -> bool:
    """Sent after Lesson 1 is completed on the intro plan: invitation to buy the full programme."""
    frontend_url = os.getenv("FRONTEND_URL", "https://voicecontrol.tech")
    nxt = RINA_LESSONS_META[2]
    subject = "You finished Lesson 1. Ready for the next step?"
    inner = f"""    <div style="padding:28px 0 8px;">
      <p style="font-size:26px;color:{_INK};line-height:1.4;margin:0 0 20px;">Hi, {_get_first_name(user.name)},</p>
    </div>
    <h1 style="font-family:{_SERIF};font-size:32px;font-weight:700;color:{_INK};margin:0 0 10px;line-height:1.2;">Lesson 1 complete.</h1>
    <p style="font-size:16px;color:{_MUTED};margin:0 0 24px;">You have taken the first step in becoming irresistible.</p>
    <div style="height:1px;background:{_LINE};margin:0 0 28px;"></div>
    <p style="font-size:17px;color:{_MUTED};line-height:1.75;margin:0 0 28px;">Eight more lessons are waiting, each with its own cinematic film, exercises and a live session with Rina.</p>
    <div style="background:#FFFFFF;border:1px solid {_LINE};border-radius:12px;padding:20px 22px;margin:0 0 32px;">
      <p style="font-size:11px;letter-spacing:0.18em;text-transform:uppercase;color:{_GOLD};font-weight:600;margin:0 0 8px;font-family:{_SANS};">Next up</p>
      <p style="font-family:{_SERIF};font-size:19px;font-weight:700;color:{_INK};margin:0 0 4px;">Lesson 2. {nxt[0]}</p>
      <p style="font-size:15px;color:{_MUTED};line-height:1.6;margin:0;">{nxt[1]}</p>
    </div>
    {_rina_button(_app_link(frontend_url, "/rina-course"), "Unlock the complete programme &rarr;")}"""
    return _rina_send(user, db, "rina_upgrade_invite", subject, _rina_shell(frontend_url, inner))


def send_academy_certificate_email(user: models.User, number: str, db: Session) -> bool:
    """Sent automatically when all nine core Academy lessons are completed (certificate issued)."""
    frontend_url = os.getenv("FRONTEND_URL", "https://voicecontrol.tech")
    subject = "Your Voice Control AI Academy certificate"
    inner = f"""    <div style="padding:28px 0 8px;">
      <p style="font-size:26px;color:{_INK};line-height:1.4;margin:0 0 20px;">Hi, {_get_first_name(user.name)},</p>
    </div>
    <h1 style="font-family:{_SERIF};font-size:36px;font-weight:700;color:{_INK};margin:0 0 10px;line-height:1.15;">Congratulations.</h1>
    <p style="font-size:16px;color:{_MUTED};margin:0 0 24px;">You have completed all nine lessons of Voice Control AI Academy.</p>
    <div style="height:1px;background:{_LINE};margin:0 0 28px;"></div>
    <p style="font-size:17px;color:{_MUTED};line-height:1.75;margin:0 0 24px;">Your personalised certificate of completion is ready to download from your Academy dashboard.</p>
    <div style="background:#FFFFFF;border:1px solid {_LINE};border-radius:12px;padding:20px 22px;margin:0 0 32px;">
      <p style="font-size:11px;letter-spacing:0.18em;text-transform:uppercase;color:{_GOLD};font-weight:600;margin:0 0 8px;font-family:{_SANS};">Certificate ID</p>
      <p style="font-family:{_SERIF};font-size:20px;font-weight:700;color:{_INK};margin:0;">{number}</p>
    </div>
    {_rina_button(_app_link(frontend_url, "/academy#learn"), "Download my certificate &rarr;")}"""
    return _rina_send(user, db, "academy_certificate", subject, _rina_shell(frontend_url, inner))

# ════════════════════════════════════════════════════════════
# SAY IT AI ("How should I say this?") — transactional emails
# Sent from voice_model.py in the background, once per event (EmailLog is the "already sent" record).
#   sait_welcome     first recording (first sentence heard)
#   sait_sub_<id>    subscription confirmed (thank-you + receipt summary + access link)
#   sait_topup_<id>  extra characters added
#   sait_free_used   both free sentences used (plans)
# ════════════════════════════════════════════════════════════
import html as _h

SAIT_FROM = f"Say It AI <{os.getenv('FROM_EMAIL', 'info@voicecontrol.tech')}>"
SAIT_PATH = "/how-to-say-it"


def sait_already_sent(db: Session, user_id: int, email_type: str) -> bool:
    try:
        return db.query(models.EmailLog).filter(models.EmailLog.user_id == user_id, models.EmailLog.email_type == email_type,
                                                models.EmailLog.status == "sent").first() is not None
    except Exception:
        return False


def _sait_shell(frontend_url: str, inner: str) -> str:
    return f"""<!DOCTYPE html>
<html>
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1.0"></head>
<body style="margin:0;padding:0;background:{_BG};font-family:{_SERIF};">
  <div style="max-width:560px;margin:0 auto;padding:0 24px 40px;">
    <div style="padding:36px 0 0;">
      <p style="font-family:{_SERIF};font-size:30px;font-weight:700;color:#08391f;margin:0;line-height:1.1;">Say It AI</p>
      <p style="font-family:{_SERIF};font-size:15px;font-style:italic;color:{_GOLD};margin:4px 0 0;">Every voice matters.</p>
    </div>
{inner}
    <div style="border-top:1px solid {_LINE};margin-top:12px;padding:22px 0 0;text-align:center;">
      <p style="font-size:12px;color:{_FAINT};margin:0;font-family:{_SANS};">
        Say It AI &middot; One sentence. One button.<br>
        <a href="{_app_link(frontend_url, '/settings')}" style="color:{_FAINT};text-decoration:none;">Email settings</a>
        &nbsp;&middot;&nbsp;
        <a href="{_app_link(frontend_url, '/settings?unsubscribe=1')}" style="color:{_FAINT};text-decoration:none;">Unsubscribe</a>
      </p>
    </div>
  </div>
</body>
</html>"""


def _sait_button(href: str, label: str) -> str:
    return (f'<a href="{href}" style="display:block;background:#08391f;color:#FFFFFF;padding:17px 32px;border-radius:999px;font-size:17px;'
            f'font-weight:600;text-decoration:none;text-align:center;font-family:{_SERIF};margin:0 0 16px;">{label}</a>')


def _sait_hello(user: models.User) -> str:
    return (f'<div style="padding:28px 0 8px;"><p style="font-size:24px;color:{_INK};line-height:1.4;margin:0 0 12px;">'
            f'Hi {_h.escape(_get_first_name(user.name))},</p></div>')


SAIT_LAST_ERROR = ""


def _sait_send(user: models.User, db: Session, email_type: str, subject: str, html: str) -> bool:
    global SAIT_LAST_ERROR
    SAIT_LAST_ERROR = ""
    try:
        response = resend.Emails.send({"from": SAIT_FROM, "to": user.email, "subject": subject, "html": html})
        db.add(models.EmailLog(user_id=user.id, email_type=email_type, email_subject=subject, status="sent", resend_id=response.get("id", "")))
        db.commit()
        return True
    except Exception as e:
        SAIT_LAST_ERROR = f"{type(e).__name__}: {e}"
        try:
            db.rollback()
            db.add(models.EmailLog(user_id=user.id, email_type=email_type, email_subject=subject, status="failed"))
            db.commit()
        except Exception:
            pass
        print(f"Say It email error ({email_type}): {e}")
        return False


def send_sait_welcome_email(user: models.User, db: Session, sentence: str = "") -> bool:
    """Welcome, sent when the customer hears their first sentence."""
    frontend_url = os.getenv("FRONTEND_URL", "https://voicecontrol.tech")
    subject = "Welcome to Say It AI"
    echo = ""
    if sentence:
        echo = (f'<p style="font-size:11px;letter-spacing:0.18em;text-transform:uppercase;color:{_FAINT};font-weight:600;margin:0 0 8px;font-family:{_SANS};">Your first sentence</p>'
                f'<p style="font-family:{_SERIF};font-size:22px;font-style:italic;color:{_INK};line-height:1.5;margin:0 0 28px;">&ldquo;{_h.escape(sentence[:250])}&rdquo;</p>')
    inner = f"""{_sait_hello(user)}
    <h1 style="font-family:{_SERIF};font-size:34px;font-weight:700;color:{_INK};margin:0 0 10px;line-height:1.15;">Welcome. You just heard how it should sound.</h1>
    <p style="font-size:16px;color:{_MUTED};margin:0 0 24px;">Say It AI shows you how to say a sentence before you say it: the pauses, the stress and the melody that make your words land.</p>
    <div style="height:1px;background:{_LINE};margin:0 0 28px;"></div>
    {echo}
    <p style="font-family:{_SERIF};font-size:20px;font-weight:700;color:{_INK};margin:0 0 6px;">How it works</p>
    <p style="font-size:15px;color:{_MUTED};line-height:1.9;margin:0 0 28px;">
      1. Type or paste any sentence<br>
      2. Press Say It<br>
      3. Hear it with the right intention, then say it the same way
    </p>
    <p style="font-size:15px;color:{_MUTED};line-height:1.7;margin:0 0 28px;">You have 2 free sentences. Replaying a sentence is always free, and you can switch the voice at any time.</p>
    {_sait_button(_app_link(frontend_url, SAIT_PATH), "Open Say It &rarr;")}"""
    return _sait_send(user, db, "sait_welcome", subject, _sait_shell(frontend_url, inner))


def send_sait_subscription_email(user: models.User, db: Session, key: str, plan_label: str, price: str, renews_text: str = "") -> bool:
    """Thank-you + confirmation + receipt summary after a successful subscription. `key` makes it once per payment."""
    frontend_url = os.getenv("FRONTEND_URL", "https://voicecontrol.tech")
    subject = "Thank you. Your Say It AI subscription is active"
    today = datetime.utcnow().strftime("%B %d, %Y").replace(" 0", " ")
    rows = [("Plan", plan_label), ("Amount", price), ("Date", today)]
    if renews_text:
        rows.append(("Renews", renews_text))
    rows.append(("Included", "1,000 characters per day · unlimited replays"))
    table = "".join(
        f'<tr><td style="padding:10px 0;border-bottom:1px solid {_LINE};font-size:14px;color:{_MUTED};font-family:{_SANS};">{_h.escape(k)}</td>'
        f'<td align="right" style="padding:10px 0;border-bottom:1px solid {_LINE};font-size:14px;font-weight:600;color:{_INK};font-family:{_SANS};">{_h.escape(v)}</td></tr>'
        for k, v in rows)
    inner = f"""{_sait_hello(user)}
    <h1 style="font-family:{_SERIF};font-size:34px;font-weight:700;color:{_INK};margin:0 0 10px;line-height:1.15;">Thank you.</h1>
    <p style="font-size:16px;color:{_MUTED};margin:0 0 24px;">Your subscription is confirmed. You can use Say It AI right now.</p>
    <div style="height:1px;background:{_LINE};margin:0 0 24px;"></div>
    <p style="font-size:11px;letter-spacing:0.18em;text-transform:uppercase;color:{_FAINT};font-weight:600;margin:0 0 6px;font-family:{_SANS};">Payment summary</p>
    <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin:0 0 24px;">{table}</table>
    <p style="font-size:14px;color:{_MUTED};line-height:1.7;margin:0 0 28px;">A payment receipt is also sent by our payment provider, Stripe. You can change or cancel your plan any time in <b>My Account</b> on the Say It page.</p>
    {_sait_button(_app_link(frontend_url, SAIT_PATH), "Open Say It &rarr;")}"""
    return _sait_send(user, db, f"sait_sub_{key}"[:40], subject, _sait_shell(frontend_url, inner))


def send_sait_topup_email(user: models.User, db: Session, key: str, chars: int, price: str) -> bool:
    frontend_url = os.getenv("FRONTEND_URL", "https://voicecontrol.tech")
    subject = f"{chars:,} extra characters added to your Say It AI account"
    inner = f"""{_sait_hello(user)}
    <h1 style="font-family:{_SERIF};font-size:32px;font-weight:700;color:{_INK};margin:0 0 10px;line-height:1.15;">Your extra characters are ready.</h1>
    <p style="font-size:16px;color:{_MUTED};margin:0 0 24px;">We added <b>{chars:,}</b> characters{(' (' + _h.escape(price) + ')') if price else ''} to your account. They are used after your daily allowance and do not expire at midnight.</p>
    {_sait_button(_app_link(frontend_url, SAIT_PATH), "Back to Say It &rarr;")}"""
    return _sait_send(user, db, f"sait_topup_{key}"[:40], subject, _sait_shell(frontend_url, inner))


def send_sait_free_used_email(user: models.User, db: Session) -> bool:
    """After both free sentences: the plans, and a pointer to the Rina programme."""
    frontend_url = os.getenv("FRONTEND_URL", "https://voicecontrol.tech")
    subject = "You've heard your two free sentences"
    inner = f"""{_sait_hello(user)}
    <h1 style="font-family:{_SERIF};font-size:32px;font-weight:700;color:{_INK};margin:0 0 10px;line-height:1.15;">Keep going. Your voice is getting stronger.</h1>
    <p style="font-size:16px;color:{_MUTED};margin:0 0 24px;">You have used your 2 free sentences. Replays of those sentences stay free. To hear new sentences, choose a plan:</p>
    <div style="background:#FFFFFF;border:1px solid {_LINE};border-radius:12px;padding:18px 22px;margin:0 0 24px;">
      <p style="font-size:15px;color:{_INK};line-height:1.9;margin:0;">
        <b>Weekly</b> &nbsp;{_h.escape(os.getenv('VM_PRICE_WEEKLY', '$4.99'))} / week<br>
        <b>Monthly</b> &nbsp;{_h.escape(os.getenv('VM_PRICE_MONTHLY', '$9.99'))} / month &nbsp;<span style="color:{_GOLD};font-size:12px;font-family:{_SANS};">BEST VALUE</span><br>
        <span style="color:{_MUTED};font-size:14px;">1,000 characters per day &middot; unlimited replays &middot; cancel anytime</span>
      </p>
    </div>
    {_sait_button(_app_link(frontend_url, SAIT_PATH + "#pricing"), "Choose a plan &rarr;")}
    <div style="border-top:1px solid {_LINE};padding:22px 0 4px;margin-top:8px;">
      <p style="font-size:11px;letter-spacing:0.18em;text-transform:uppercase;color:{_GOLD};font-weight:600;margin:0 0 6px;font-family:{_SANS};">Go deeper with Rina</p>
      <p style="font-size:15px;color:{_MUTED};line-height:1.7;margin:0;">Say It shows you how a sentence should sound. Rina, your personal voice coach, listens to you and helps you build that voice step by step.
        <a href="{_app_link(frontend_url, '/rina-course')}" style="color:#08391f;">Meet Rina</a></p>
    </div>"""
    return _sait_send(user, db, "sait_free_used", subject, _sait_shell(frontend_url, inner))
