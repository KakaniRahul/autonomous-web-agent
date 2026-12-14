import os
import json
import asyncio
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
    action: str             # "click", "type", "scroll", "done", or "fail"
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

async def run_agent(start_url, goal):
    global user_approved
    with open("dom_script.js", "r") as f:
        dom_js = f.read()

    if not start_url.startswith("http"):
        start_url = "https://" + start_url

    logs = "Starting cloud browser session on Steel.dev...\n"
    yield logs, "<p>Initializing live browser stream...</p>", gr.update(visible=False)

    # Create a cloud browser session on Steel.dev (includes built-in stealth)
    session = steel_client.sessions.create()
    viewer_url = session.session_viewer_url
    iframe_html = f'<iframe src="{viewer_url}" width="100%" height="600px" style="border: 2px solid #2563eb; border-radius: 8px;"></iframe>'

    logs += "Live browser connected! Opening target website...\n"
    yield logs, iframe_html, gr.update(visible=False)

    async with async_playwright() as p:
        browser = await p.chromium.connect_over_cdp(
            f"wss://connect.steel.dev?apiKey={os.environ.get('STEEL_API_KEY')}&sessionId={session.id}"
        )
        context = browser.contexts[0]
        page = context.pages[0]

        await page.goto(start_url, wait_until="domcontentloaded", timeout=30000)
        await asyncio.sleep(2)
        logs += f"Loaded: {page.url}\n"
        yield logs, iframe_html, gr.update(visible=False)

        history = []

        for step in range(1, 15):
            elements = await page.evaluate(dom_js)

            prompt = f"""
            Goal: {goal}
            Current URL: {page.url}
            Past Actions: {history}
            Visible Interactive Elements: {json.dumps(elements)}

            Decide the single next step to complete the goal on this unfamiliar site.
            Dismiss cookie banners if they block buttons. Use 'scroll' if needed.
            Set is_risky=True ONLY if clicking a final submit, delete, or purchase button.
            """

            response = client.models.generate_content(
                model="gemini-2.5-flash",
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=AgentAction,
                ),
            )

            decision = json.loads(response.text)
            logs += f"\n[Step {step}] Thought: {decision['thought']}\n"
            yield logs, iframe_html, gr.update(visible=False)

            if decision["action"] in ["done", "fail"]:
                logs += f"\nResult: {decision['thought']}\n"
                yield logs, iframe_html, gr.update(visible=False)
                break

            if decision["is_risky"]:
                approval_event.clear()
                logs += f"SAFETY PAUSE: Agent wants to {decision['action']} element #{decision['element_id']}. Approve or Reject!\n"
                yield logs, iframe_html, gr.update(visible=True)
                await approval_event.wait()

                if not user_approved:
                    logs += "Action rejected by user. Agent stopped.\n"
                    yield logs, iframe_html, gr.update(visible=False)
                    break
                logs += "Approved by user!\n"

            selector = f"[data-agent-id='{decision['element_id']}']"
            try:
                if decision["element_id"] > 0:
                    await page.evaluate(f"""
                        const el = document.querySelector("{selector}");
                        if (el) el.style.border = '3px solid red';
                    """)
                    await asyncio.sleep(0.6)

                if decision["action"] == "click":
                    try:
                        await page.click(selector, timeout=4000)
                    except Exception:
                        await page.evaluate(f"document.querySelector(\"{selector}\")?.click()")
                elif decision["action"] == "type":
                    await page.fill(selector, decision["text"], timeout=4000)
                    await page.press(selector, "Enter")
                elif decision["action"] == "scroll":
                    await page.mouse.wheel(0, 500)

                await asyncio.sleep(2)
                history.append(decision)
            except Exception as e:
                history.append(f"Action failed: {str(e)}")
                logs += "Recovering from minor error and replanning...\n"
                yield logs, iframe_html, gr.update(visible=False)

        await browser.close()
        steel_client.sessions.release(session.id)
        logs += "\nSession closed cleanly."
        yield logs, iframe_html, gr.update(visible=False)

with gr.Blocks(theme=gr.themes.Soft(), title="Autonomous Web Task Agent") as demo:
    gr.Markdown("# Autonomous Web Task Agent (Live Real-Time Browser)")
    with gr.Row():
        with gr.Column(scale=1):
            url_input = gr.Textbox(label="Target Website URL", value="https://toscrape.com")
            goal_input = gr.Textbox(label="Natural Language Task", value="Click on Travel category and open the first book")
            start_btn = gr.Button("Launch Autonomous Agent", variant="primary")

            with gr.Group(visible=False) as confirm_box:
                gr.Markdown("### Safe Action Confirmation Required")
                with gr.Row():
                    yes_btn = gr.Button("Approve Action", variant="primary")
                    no_btn = gr.Button("Reject & Stop", variant="stop")

            log_output = gr.Textbox(label="Live Agent Reasoning & State Log", lines=15, interactive=False)

        with gr.Column(scale=2):
            live_browser = gr.HTML(label="Live Real-Time Browser Screen", value="<div style='height:600px; background:#1e1e1e; color:#888; display:flex; align-items:center; justify-content:center; border-radius:8px;'>Click 'Launch Autonomous Agent' to start live browser stream</div>")

    start_btn.click(fn=run_agent, inputs=[url_input, goal_input], outputs=[log_output, live_browser, confirm_box])
    yes_btn.click(fn=approve_action, outputs=[confirm_box])
    no_btn.click(fn=reject_action, outputs=[confirm_box])

port = int(os.environ.get("PORT", 7860))
demo.launch(server_name="0.0.0", server_port=port)
