import os
import json
import base64
import asyncio
import traceback
import gradio as gr
from steel import Steel
from playwright.async_api import async_playwright
from google import genai
from google.genai import types
from pydantic import BaseModel

client = genai.Client(api_key=os.environ.get("GEMINI_API_KEY"))
steel_client = Steel(steel_api_key=os.environ.get("STEEL_API_KEY"))

class AgentAction(BaseModel):
    thought: str
    action: str             # "click", "type", "scroll", "go_back", "wait_for_human", "done", or "fail"
    element_id: int = 0
    text: str = ""
    is_risky: bool = False  # True if submitting forms, buying, or deleting

approval_event = asyncio.Event()
user_approved = False

def approve_action():
    global user_approved
    user_approved = True
    approval_event.set()
    return gr.update(visible=False)

def reject_action():
    global user_approved
    user_approved = False
    approval_event.set()
    return gr.update(visible=False)

async def render_live_view(page, viewer_url):
    try:
        img_bytes = await page.screenshot(type="jpeg", quality=65)
        b64 = base64.b64encode(img_bytes).decode("utf-8")
        return (
            '<div style="border: 2px solid #2563eb; border-radius: 8px; overflow: hidden; background: #111;">'
            '<div style="background: #1e293b; padding: 8px 12px; display: flex; justify-content: space-between; align-items: center;">'
            f'<span style="color: #38bdf8; font-weight: bold;">LIVE BROWSER STREAM: {page.url[:55]}</span>'
            f'<a href="{viewer_url}" target="_blank" style="background: #2563eb; color: white; padding: 4px 10px; border-radius: 4px; text-decoration: none; font-size: 12px;">Open Interactive Steel Tab ↗</a>'
            '</div>'
            f'<img src="data:image/jpeg;base64,{b64}" style="width: 100%; display: block;" />'
            '</div>'
        )
    except Exception:
        return f'<p>View live session here: <a href="{viewer_url}" target="_blank">{viewer_url}</a></p>'

async def run_agent(start_url, goal):
    global user_approved
    session = None
    view_html = (
        "<div style='height:550px; background:#1e1e1e; color:#888; "
        "display:flex; align-items:center; justify-content:center; border-radius:8px;'>"
        "Waiting for browser session...</div>"
    )
    logs = ""

    try:
        with open("dom_script.js", "r") as f:
            dom_js = f.read()

        if not start_url.startswith("http"):
            start_url = "https://" + start_url

        logs = "Starting cloud browser session on Steel.dev...\n"
        yield logs, view_html, gr.update(visible=False), ""

        session = steel_client.sessions.create()
        viewer_url = session.session_viewer_url

        logs += "Live browser connected! Opening target website...\n"
        yield logs, view_html, gr.update(visible=False), ""

        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(
                f"wss://connect.steel.dev?apiKey={os.environ.get('STEEL_API_KEY')}&sessionId={session.id}"
            )
            context = browser.contexts[0]
            page = context.pages[0]

            await page.goto(start_url, wait_until="domcontentloaded", timeout=30000)
            await asyncio.sleep(1.5)
            view_html = await render_live_view(page, viewer_url)
            logs += f"Loaded: {page.url}\n"
            yield logs, view_html, gr.update(visible=False), ""

            history = []

            for step in range(1, 15):
                elements = await page.evaluate(dom_js)

                prompt = f"""
                Goal: {goal}
                Current URL: {page.url}
                Past Actions: {history}
                Visible Interactive Elements: {json.dumps(elements[:80])}

                Decide the single next step to complete the goal on this unfamiliar site.
                Rules:
                - Always include element_id (use 0 if action is 'scroll', 'go_back', 'wait_for_human', 'done', or 'fail').
                - If a CAPTCHA, bot check, or manual login screen appears, set action='wait_for_human' so the user can complete it in the interactive browser tab.
                - Use 'go_back' if you navigated to a dead-end page.
                - Dismiss cookie banners if they block buttons. Use 'scroll' if needed.
                - Set is_risky=True ONLY if clicking a final submit, delete, or purchase button.
                """

                response = client.models.generate_content(
                    model="gemini-3.5-flash-lite",
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_schema=AgentAction,
                    ),
                )

                decision = json.loads(response.text)
                thought = decision.get("thought", "Thinking...")
                action = decision.get("action", "fail")
                el_id = decision.get("element_id", 0)
                text_val = decision.get("text", "")
                is_risky = decision.get("is_risky", False)

                logs += f"\n[Step {step}] Thought: {thought}\n"
                yield logs, view_html, gr.update(visible=False), ""

                if action in ["done", "fail"]:
                    logs += f"\nResult: {thought}\n"
                    view_html = await render_live_view(page, viewer_url)
                    yield logs, view_html, gr.update(visible=False), ""
                    break

                if action == "wait_for_human":
                    approval_event.clear()
                    view_html = await render_live_view(page, viewer_url)
                    alert_msg = "### Human Verification Needed\nClick **Open Interactive Steel Tab ↗** on the right, solve the CAPTCHA or log in manually, then click **Approve / Resume** below."
                    logs += "PAUSED FOR HUMAN INTERVENTION: Waiting for you to complete verification in the Steel tab...\n"
                    yield logs, view_html, gr.update(visible=True), alert_msg
                    await approval_event.wait()

                    if not user_approved:
                        logs += "Stopped by user.\n"
                        yield logs, view_html, gr.update(visible=False), ""
                        break

                    logs += "Resuming autonomous execution...\n"
                    await asyncio.sleep(2)
                    view_html = await render_live_view(page, viewer_url)
                    history.append("Human completed manual verification/CAPTCHA")
                    yield logs, view_html, gr.update(visible=False), ""
                    continue

                if is_risky:
                    approval_event.clear()
                    alert_msg = f"### Safe Action Confirmation Required\nAgent wants to **{action}** element **#{el_id}**. Approve?"
                    logs += f"SAFETY PAUSE: Agent wants to {action} element #{el_id}. Approve or Reject!\n"
                    yield logs, view_html, gr.update(visible=True), alert_msg
                    await approval_event.wait()

                    if not user_approved:
                        logs += "Action rejected by user. Agent stopped.\n"
                        yield logs, view_html, gr.update(visible=False), ""
                        break
                    logs += "Approved by user!\n"

                selector = f"[data-agent-id='{el_id}']"
                try:
                    if el_id > 0:
                        await page.evaluate(f"""
                            const el = document.querySelector("{selector}");
                            if (el) el.style.border = '3px solid red';
                        """)
                        view_html = await render_live_view(page, viewer_url)
                        yield logs, view_html, gr.update(visible=False), ""
                        await asyncio.sleep(0.5)

                    if action == "click" and el_id > 0:
                        try:
                            await page.click(selector, timeout=4000)
                        except Exception:
                            await page.evaluate(f"document.querySelector(\"{selector}\")?.click()")
                    elif action == "type" and el_id > 0:
                        tag_name = await page.evaluate(f"document.querySelector(\"{selector}\")?.tagName.toLowerCase()")
                        if tag_name == "select":
                            await page.select_option(selector, label=text_val)
                        else:
                            await page.fill(selector, text_val, timeout=4000)
                            await page.press(selector, "Enter")
                    elif action == "scroll":
                        await page.mouse.wheel(0, 500)
                    elif action == "go_back":
                        await page.go_back(timeout=10000)

                    await asyncio.sleep(1.5)

                    # Automatically switch to the newest tab if a link opened a new tab
                    if len(context.pages) > 1:
                        page = context.pages[-1]
                        await page.bring_to_front()

                    view_html = await render_live_view(page, viewer_url)
                    history.append(decision)
                    yield logs, view_html, gr.update(visible=False), ""
                except Exception as e:
                    history.append(f"Action failed: {str(e)}")
                    logs += "Recovering from minor error and replanning...\n"
                    yield logs, view_html, gr.update(visible=False), ""

            await browser.close()

    except Exception as e:
        logs += f"\nERROR DETAILS:\n{str(e)}\n{traceback.format_exc()[-300:]}"
        yield logs, view_html, gr.update(visible=False), ""
    finally:
        if session:
            try:
                steel_client.sessions.release(session.id)
                logs += "\nCloud browser session closed cleanly."
                yield logs, view_html, gr.update(visible=False), ""
            except Exception:
                pass

placeholder_html = (
    "<div style='height:550px; background:#1e1e1e; color:#888; "
    "display:flex; align-items:center; justify-content:center; border-radius:8px;'>"
    "Click 'Launch Autonomous Agent' to start live browser stream</div>"
)

with gr.Blocks(title="Autonomous Web Task Agent") as demo:
    gr.Markdown("# Autonomous Web Task Agent (Problem Statement 01)")
    with gr.Row():
        with gr.Column(scale=1):
            url_input = gr.Textbox(label="Target Website URL", value="https://books.toscrape.com")
            goal_input = gr.Textbox(label="Natural Language Task", value="Click on Travel category and open the first book")
            start_btn = gr.Button("Launch Autonomous Agent", variant="primary")

            with gr.Group(visible=False) as confirm_box:
                confirm_label = gr.Markdown("### Action Required")
                with gr.Row():
                    yes_btn = gr.Button("Approve / Resume", variant="primary")
                    no_btn = gr.Button("Reject & Stop", variant="stop")

            log_output = gr.Textbox(label="Live Agent Reasoning & State Log", lines=15, interactive=False)

        with gr.Column(scale=2):
            live_browser = gr.HTML(label="Live Browser Screen", value=placeholder_html)

    start_btn.click(fn=run_agent, inputs=[url_input, goal_input], outputs=[log_output, live_browser, confirm_box, confirm_label])
    yes_btn.click(fn=approve_action, outputs=[confirm_box])
    no_btn.click(fn=reject_action, outputs=[confirm_box])

port = int(os.environ.get("PORT", 7860))
demo.launch(server_name="0.0.0.0", server_port=port)
