import os
import json
import base64
import asyncio
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from steel import Steel
from playwright.async_api import async_playwright
from google import genai
from google.genai import types
from pydantic import BaseModel
from addons import classify_prompt, is_agent_stuck, verify_goal_achieved

app = FastAPI()
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

client = genai.Client(api_key=os.environ.get("GEMINI_API_KEY"))
steel_client = Steel(steel_api_key=os.environ.get("STEEL_API_KEY"))

KNOWN_SITES = {
    "youtube": "https://youtube.com",
    "wikipedia": "https://wikipedia.org",
    "github": "https://github.com",
    "amazon": "https://amazon.in",
    "flipkart": "https://flipkart.com",
    "ebay": "https://ebay.com",
    "flights": "https://google.com",
    "weather": "https://timeanddate.com",
}

def resolve_initial_url(start_url: str, goal: str) -> str:
    if start_url:
        return start_url if start_url.startswith("http") else "https://" + start_url
    lower = goal.lower()
    for key, url in KNOWN_SITES.items():
        if key in lower:
            return url
    return "https://duckduckgo.com" + goal.replace(" ", "+")

class ChoiceOption(BaseModel):
    label: str
    value: str
    description: str = ""

class AgentStep(BaseModel):
    thought: str
    operation: str
    label: str
    evidence: str
    action: str
    element_id: int = 0
    text: str = ""
    is_risky: bool = False
    choices: list[ChoiceOption] = []

async def send_frame(ws: WebSocket, page, viewer_url: str):
    try:
        img_bytes = await page.screenshot(type="jpeg", quality=45)
        b64 = base64.b64encode(img_bytes).decode("utf-8")
        await ws.send_json({
            "type": "frame",
            "image": f"data:image/jpeg;base64,{b64}",
            "url": page.url,
            "viewer_url": viewer_url
        })
    except Exception:
        pass

@app.get("/")
def health():
    return {"status": "Autonomous Web Agent API Running"}
@app.websocket("/")
@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    await ws.accept()
    pause_event = asyncio.Event()
    pause_event.set()
    user_choice_data = {}
    session = None

    async def listen_controls(start_queue: asyncio.Queue):
        try:
            while True:
                msg = await ws.receive_json()
                msg_type = msg.get("type")
                if msg_type == "start":
                    await start_queue.put(msg)
                elif msg_type == "pause":
                    pause_event.clear()
                    await ws.send_json({"type": "pause", "reason": "manual", "summary": "Paused by user. Click Done / Resume to continue."})
                elif msg_type in ["resume", "select_choice"]:
                    user_choice_data.clear()
                    user_choice_data.update(msg)
                    pause_event.set()
                elif msg_type == "stop":
                    pause_event.set()
                    raise WebSocketDisconnect()
        except WebSocketDisconnect:
            pass

    start_queue = asyncio.Queue()
    listener_task = asyncio.create_task(listen_controls(start_queue))

    try:
        start_msg = await start_queue.get()
        raw_url = start_msg.get("url", "").strip()
        goal = start_msg.get("goal", "").strip()
        lang = start_msg.get("lang", "en-IN")

        with open("dom_script.js", "r") as f:
            dom_js = f.read()

        category = classify_prompt(client, goal)
        await ws.send_json({"type": "route_init", "category": category})

        session = steel_client.sessions.create()
        viewer_url = session.session_viewer_url

        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(
                f"wss://connect.steel.dev?apiKey={os.environ.get('STEEL_API_KEY')}&sessionId={session.id}"
            )
            context = browser.contexts[0]
            page = context.pages[0]

            target_url = resolve_initial_url(raw_url, goal)
            await page.goto(target_url, wait_until="domcontentloaded", timeout=25000)
            await asyncio.sleep(0.8)
            await send_frame(ws, page, viewer_url)

            history = []

            for step in range(1, 16):
                await pause_event.wait()

                if len(context.pages) > 1:
                    page = context.pages[-1]
                    await page.bring_to_front()

                if is_agent_stuck(history):
                    pause_event.clear()
                    await ws.send_json({
                        "type": "pause",
                        "reason": "stuck",
                        "summary": "Agent needs help here. Click the target in the interactive tab and press Done / Resume."
                    })
                    await pause_event.wait()
                    history.append({"action": "user_helped", "url": page.url, "element_id": 0})

                elements = await page.evaluate(dom_js)

                prompt = f"""
                User Goal: {goal}
                Language: {lang} (Write 'thought', 'label', 'evidence', and choice labels in this language!)
                URL: {page.url}
                Past Actions: {history[-4:]}
                User Choice: {json.dumps(user_choice_data)}
                Elements: {json.dumps(elements[:55])}

                Rules:
                1. Pick operation: 'search', 'explore', 'filter', 'compare', 'form', 'input', 'approve', 'verify', or 'branch'.
                2. If search shows multiple candidate sites for an ambiguous name, set action='present_choices' with top 4 sites (label + URL in value).
                3. If user asked to compare/select among multiple products, extract top 4 options and set action='present_choices'.
                4. If CAPTCHA appears, set action='wait_for_human'.
                5. Skip non-mandatory login pop-ups. If login is mandatory and credentials were NOT provided, set action='wait_for_human'.
                6. Set is_risky=True before final payment, form submit, or delete.
                7. As soon as the goal is reached, set action='done' immediately with a clear final summary in 'thought'.
                """

                response = client.models.generate_content(
                    model="gemini-3.5-flash-lite",
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_schema=AgentStep,
                    ),
                )

                decision = json.loads(response.text)
                await ws.send_json({
                    "type": "step_update",
                    "operation": decision.get("operation", "explore"),
                    "label": decision.get("label", "Step"),
                    "thought": decision.get("thought", ""),
                    "evidence": decision.get("evidence", page.url),
                    "url": page.url
                })
                action = decision.get("action")

                if action == "present_choices":
                    pause_event.clear()
                    await ws.send_json({
                        "type": "pause",
                        "reason": "choices",
                        "summary": decision.get("thought"),
                        "choices": decision.get("choices", [])
                    })
                    await pause_event.wait()
                    chosen = user_choice_data.get("value", "")
                    if chosen.startswith("http"):
                        await page.goto(chosen, wait_until="domcontentloaded", timeout=25000)
                        await asyncio.sleep(0.8)
                        await send_frame(ws, page, viewer_url)
                    history.append({"action": "user_selected", "value": chosen, "url": page.url})
                    continue

                if action == "wait_for_human" or decision.get("is_risky"):
                    pause_event.clear()
                    await ws.send_json({
                        "type": "pause",
                        "reason": "human_required" if action == "wait_for_human" else "risky_action",
                        "summary": decision.get("thought")
                    })
                    await pause_event.wait()
                    if action == "wait_for_human":
                        await send_frame(ws, page, viewer_url)
                        history.append({"action": "human_verified", "url": page.url})
                        continue

                if action == "done":
                    achieved, reason = verify_goal_achieved(client, goal, page.url, json.dumps(elements[:35]))
                    if not achieved and step < 12:
                        history.append({"action": "recheck_failed", "reason": reason})
                        continue
                    await send_frame(ws, page, viewer_url)
                    await ws.send_json({
                        "type": "done",
                        "summary": decision.get("thought"),
                        "url": page.url
                    })
                    break

                el_id = decision.get("element_id", 0)
                selector = f"[data-agent-id='{el_id}']"
                try:
                    if action == "click" and el_id > 0:
                        await page.click(selector, timeout=3000)
                    elif action == "type" and el_id > 0:
                        await page.fill(selector, decision.get("text", ""), timeout=3000)
                        await page.press(selector, "Enter")
                    elif action == "scroll":
                        await page.mouse.wheel(0, 500)
                    elif action == "go_back":
                        await page.go_back()

                    await asyncio.sleep(0.7)
                    await send_frame(ws, page, viewer_url)
                    history.append({"url": page.url, "action": action, "element_id": el_id})
                except Exception as e:
                    history.append({"url": page.url, "action": "error", "error": str(e)[:60]})

            await browser.close()
    finally:
        listener_task.cancel()
        if session:
            try:
                steel_client.sessions.release(session.id)
            except Exception:
                pass
