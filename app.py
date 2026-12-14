import os
import io
import json
import asyncio
import requests
from PIL import Image
import gradio as gr
from playwright.async_api import async_playwright
from google import genai
from google.genai import types
from pydantic import BaseModel

client = genai.Client(api_key=os.environ.get("GEMINI_API_KEY"))
PROXY_URL = os.environ.get("PROXY_URL", "").strip()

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

async def get_frame(page):
    try:
        img_bytes = await page.screenshot(type="jpeg", quality=60)
        return Image.open(io.BytesIO(img_bytes))
    except Exception:
        return None

def parse_proxy(proxy_str):
    if not proxy_str:
        return None
    clean = proxy_str.replace("http://", "").replace("https://", "")
    if "@" in clean:
        creds, server = clean.split("@", 1)
        user, pwd = creds.split(":", 1)
        return {"server": f"http://{server}", "username": user, "password": pwd}
    return {"server": f"http://{clean}"}

async def run_agent(start_url, goal, use_proxy):
    global user_approved
    with open("dom_script.js", "r") as f:
        dom_js = f.read()

    if not start_url.startswith("http"):
        start_url = "https://" + start_url

    logs = f"Launching stealth browser for {start_url}...\n"
    yield logs, None, gr.update(visible=False)

    proxy_config = parse_proxy(PROXY_URL) if use_proxy else None
    if use_proxy and proxy_config:
        logs += "Routing traffic through Proxy IP...\n"
        yield logs, None, gr.update(visible=False)

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            proxy=proxy_config,
            args=[
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu",
                "--single-process",
                "--disable-blink-features=AutomationControlled"
            ]
        )
        context = await browser.new_context(
            viewport={"width": 1280, "height": 800},
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            locale="en-US"
        )
        # Built-in stealth script to hide automation flag without external libraries
        await context.add_init_script("""
            Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
        """)
        page = await context.new_page()

        try:
            await page.goto(start_url, wait_until="domcontentloaded", timeout=30000)
        except Exception as e:
            logs += f"Direct load warning: {str(e)[:60]}\n"

        await asyncio.sleep(2)
        frame = await get_frame(page)
        logs += f"Loaded: {page.url}\n"
        yield logs, frame, gr.update(visible=False)

        history = []

        for step in range(1, 15):
            elements = await page.evaluate(dom_js)

            jina_context = ""
            if len(elements) == 0:
                logs += "Using Jina AI Reader fallback to read restricted page...\n"
                try:
                    r = requests.get(f"https://jina.ai{page.url}", timeout=15)
                    jina_context = r.text[:3000]
                except Exception:
                    pass

            prompt = f"""
            Goal: {goal}
            Current URL: {page.url}
            Past Actions: {history}
            Visible Interactive Elements: {json.dumps(elements)}
            Fallback Page Text (if elements empty): {jina_context}

            Decide the single next step to complete the goal on this unfamiliar site.
            Dismiss cookie banners if they block buttons. Use 'scroll' if needed.
            Set is_risky=True ONLY if clicking a final submit, delete, or purchase button.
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
            logs += f"\n[Step {step}] Thought: {decision['thought']}\n"
            yield logs, frame, gr.update(visible=False)

            if decision["action"] in ["done", "fail"]:
                logs += f"\nResult: {decision['thought']}\n"
                frame = await get_frame(page)
                yield logs, frame, gr.update(visible=False)
                break

            if decision["is_risky"]:
                approval_event.clear()
                logs += f"SAFETY PAUSE: Agent wants to {decision['action']} element #{decision['element_id']}. Approve or Reject!\n"
                yield logs, frame, gr.update(visible=True)
                await approval_event.wait()

                if not user_approved:
                    logs += "Action rejected by user. Agent stopped.\n"
                    yield logs, frame, gr.update(visible=False)
                    break
                logs += "Approved by user!\n"

            selector = f"[data-agent-id='{decision['element_id']}']"
            try:
                if decision["element_id"] > 0:
                    await page.evaluate(f"""
                        const el = document.querySelector("{selector}");
                        if (el) el.style.border = '3px solid red';
                    """)
                    frame = await get_frame(page)
                    yield logs, frame, gr.update(visible=False)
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
                frame = await get_frame(page)
                history.append(decision)
                yield logs, frame, gr.update(visible=False)
            except Exception as e:
                history.append(f"Action failed: {str(e)}")
                logs += "Recovering from minor error and replanning...\n"
                yield logs, frame, gr.update(visible=False)

        await browser.close()

with gr.Blocks(theme=gr.themes.Soft(), title="Autonomous Web Task Agent") as demo:
    gr.Markdown("# Autonomous Web Task Agent (Problem Statement 01)")
    with gr.Row():
        with gr.Column(scale=1):
            url_input = gr.Textbox(label="Target Website URL", value="https://toscrape.com")
            goal_input = gr.Textbox(label="Natural Language Task", value="Click on Travel category and open the first book")
            proxy_toggle = gr.Checkbox(label="Use Proxy IP (Prevents Cloud IP Blocks)", value=False)
            start_btn = gr.Button("Launch Autonomous Agent", variant="primary")

            with gr.Group(visible=False) as confirm_box:
                gr.Markdown("### Safe Action Confirmation Required")
                with gr.Row():
                    yes_btn = gr.Button("Approve Action", variant="primary")
                    no_btn = gr.Button("Reject & Stop", variant="stop")

            log_output = gr.Textbox(label="Live Agent Reasoning & State Log", lines=13, interactive=False)

        with gr.Column(scale=2):
            live_screen = gr.Image(label="Live Interactive Agent View", type="pil")

    start_btn.click(fn=run_agent, inputs=[url_input, goal_input, proxy_toggle], outputs=[log_output, live_screen, confirm_box])
    yes_btn.click(fn=approve_action, outputs=[confirm_box])
    no_btn.click(fn=reject_action, outputs=[confirm_box])

port = int(os.environ.get("PORT", 7860))
demo.launch(server_name="0.0.0.0", server_port=port)
