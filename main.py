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

class ChoiceOption(BaseModel):
    label: str
    value: str
    description: str = ""

class AgentStep(BaseModel):
    thought: str
    route_step: int
    action: str
    element_id: int = 0
    text: str = ""
    is_risky: bool = False
    choices: list[ChoiceOption] = []

async def send_frame(ws: WebSocket, page, viewer_url: str):
    try:
        img_bytes = await page.screenshot(type="jpeg", quality=60)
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
                    await ws.send_json({"type": "pause", "reason": "manual", "summary": "Paused by user. Click Resume to continue."})
                elif msg_type in ["resume", "select_choice"]:
                    user_choice_data.clear()
                    user_choice_data.update(msg)
                    pause_event.set()
        except WebSocketDisconnect:
            pass

    start_queue = asyncio.Queue()
    listener_task = asyncio.create_task(listen_controls(start_queue))

    try:
        start_msg = await start_queue.get()
        start_url = start_msg.get("url", "").strip()
        goal = start_msg.get("goal", "").strip()
        lang = start_msg.get("lang", "en-IN")

        with open("dom_script.js", "r") as f:
            dom_js = f.read()

        category = classify_prompt(client, goal)
        await ws.send_json({"type": "route_init", "category": category, "active_step": 1})

        session = steel_client.sessions.create()
        viewer_url = session.session_viewer_url

        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(
                f"wss://connect.steel.dev?apiKey={os.environ.get('STEEL_API_KEY')}&sessionId={session.id}"
            )
            context = browser.contexts[0]
            page = context.pages[0]

            if not start_url:
                search_q = goal.replace(" ", "+")
                start_url = f"https://google.com{search_q}"
            elif not start_url.startswith("http"):
                start_url = "https://" + start_url

            await page.goto(start_url, wait_until="domcontentloaded", timeout=30000)
            await asyncio.sleep(1.5)
            await send_frame(ws, page, viewer_url)

            history = []

            for step in range(1, 20):
                await pause_event.wait()

                if len(context.pages) > 1:
                    page = context.pages[-1]
                    await page.bring_to_front()

                if is_agent_stuck(history):
                    pause_event.clear()
                    await ws.send_json({
                        "type": "pause",
                        "reason": "stuck",
                        "summary": "I seem stuck repeating an action. Click the target in the interactive tab and press Resume."
                    })
                    await pause_event.wait()
                    history.append({"action": "user_helped", "url": page.url, "element_id": 0})

                elements = await page.evaluate(dom_js)

                prompt = f"""
                User Goal: {goal}
                Response Language: {lang} (Write 'thought' and choice labels/descriptions in this language!)
                Current URL: {page.url}
                Past Actions: {history[-5:]}
                User Selection: {json.dumps(user_choice_data)}
                Visible Elements: {json.dumps(elements[:85])}

                Rules:
                1. Set route_step (1 to 5) matching progress in category '{category}'.
                2. If Google search shows multiple candidate sites for an ambiguous name, set action='present_choices' with top 4 websites (label + URL in value).
                3. If user asked to find/compare multiple products (e.g., laptops under 80k), extract top 4 options and set action='present_choices' so user picks one before adding to cart.
                4. If CAPTCHA appears, set action='wait_for_human'.
                5. If a login modal has a Skip/Close/Guest button, click it. If login is mandatory and credentials are NOT in the prompt, set action='wait_for_human'. If credentials WERE in the prompt, type them in.
                6. Set is_risky=True before final payment, form submission, or deletion.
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
                    "route_step": decision.get("route_step", 2),
                    "thought": decision.get("thought", ""),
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
                        await page.goto(chosen, wait_until="domcontentloaded", timeout=30000)
                        await asyncio.sleep(1.5)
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
                    achieved, reason = verify_goal_achieved(client, goal, page.url, json.dumps(elements[:40]))
                    if not achieved and step < 17:
                        history.append({"action": "recheck_failed", "reason": reason})
                        continue
                    await send_frame(ws, page, viewer_url)
                    await ws.send_json({
                        "type": "done",
                        "route_step": 5,
                        "summary": decision.get("thought")
                    })
                    break

                el_id = decision.get("element_id", 0)
                selector = f"[data-agent-id='{el_id}']"
                try:
                    if action == "click" and el_id > 0:
                        await page.click(selector, timeout=4000)
                    elif action == "type" and el_id > 0:
                        await page.fill(selector, decision.get("text", ""), timeout=4000)
                        await page.press(selector, "Enter")
                    elif action == "scroll":
                        await page.mouse.wheel(0, 500)
                    elif action == "go_back":
                        await page.go_back()

                    await asyncio.sleep(1.5)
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
