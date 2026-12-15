import os
import json
import base64
import asyncio
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from steel import Steel
from playwright.async_api import async_playwright
from groq import Groq

app = FastAPI()
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

groq_client = Groq(api_key=os.environ.get("GROQ_API_KEY"))
steel_client = Steel(steel_api_key=os.environ.get("STEEL_API_KEY"))

DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

KNOWN_SITES = {
    "youtube": "https://youtube.com",
    "wikipedia": "https://wikipedia.org",
    "github": "https://github.com",
    "ebay": "https://ebay.in",
    "amazon": "https://amazon.in",
    "flipkart": "https://flipkart.com",
    "myntra": "https://myntra.com",
    "irctc": "https://irctc.co.in",
    "weather": "https://timeanddate.com",
    "books": "https://toscrape.com",
}


def resolve_initial_url(start_url: str, goal: str) -> str:
    if start_url:
        return start_url if start_url.startswith("http") else "https://" + start_url
    lower = goal.lower()
    for key, url in KNOWN_SITES.items():
        if key in lower:
            return url
    return "https://duckduckgo.com" + goal.replace(" ", "+")


def quick_classify(goal: str) -> str:
    g = goal.lower()
    if any(w in g for w in ["buy", "shop", "price", "cart", "product", "amazon", "ebay", "flipkart"]):
        return "shopping"
    if any(w in g for w in ["form", "register", "login", "sign up", "submit", "apply"]):
        return "forms"
    if any(w in g for w in ["account", "profile", "password", "settings"]):
        return "account"
    return "research"

async def send_frame(ws: WebSocket, page, viewer_url: str):
    try:
        img_bytes = await page.screenshot(type="jpeg", quality=40)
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
                    await ws.send_json({
                        "type": "pause",
                        "reason": "manual",
                        "summary": "Paused by user. Click Done / Resume to continue."
                    })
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

        await ws.send_json({"type": "route_init", "category": quick_classify(goal)})

        session = steel_client.sessions.create(user_agent=DESKTOP_UA)
        viewer_url = session.session_viewer_url

        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(
                f"wss://connect.steel.dev?apiKey={os.environ.get('STEEL_API_KEY')}&sessionId={session.id}"
            )
            context = browser.contexts[0]
            page = context.pages[0]
            await page.set_extra_http_headers({"Accept-Language": "en-IN,en;q=0.9,kn;q=0.8,hi;q=0.8"})
            await context.grant_permissions(["geolocation"])
            await context.set_geolocation({"latitude": 15.1394, "longitude": 76.9214})


            target_url = resolve_initial_url(raw_url, goal)
            await page.goto(target_url, wait_until="domcontentloaded", timeout=20000)
            await asyncio.sleep(0.5)
            await send_frame(ws, page, viewer_url)

            history = []

            for step in range(1, 15):
                await pause_event.wait()

                if len(context.pages) > 1:
                    page = context.pages[-1]
                    await page.bring_to_front()

                # Stuck detector: pause if last 3 actions repeated the exact same element
                if len(history) >= 3 and len({(h.get("action"), h.get("element_id")) for h in history[-3:]}) == 1:
                    pause_event.clear()
                    await ws.send_json({
                        "type": "pause",
                        "reason": "stuck",
                        "summary": "Agent needs help here. Interact in the live tab, then click Done / Resume."
                    })
                    await pause_event.wait()
                    history.append({"action": "user_helped", "url": page.url, "element_id": 0})

                try:
                    elements = await page.evaluate(dom_js)
                except Exception:
                    await asyncio.sleep(0.5)
                    elements = await page.evaluate(dom_js)

                system_prompt = (
                    "You are an autonomous web agent. Return ONLY valid JSON with keys: "
                    "thought (string), operation (search|explore|filter|compare|form|input|approve|verify|branch), "
                    "label (short 2-word title), evidence (string), "
                    "action (click|type|scroll|go_back|present_choices|wait_for_human|done), "
                    "element_id (int), text (string), is_risky (bool), "
                    "choices (array of {label, value, description}).\n"
                    "Rules:\n"
                    "1. Write thought, label, and evidence in Language: " + lang + ".\n"
                    "2. Use element_id from Elements to click buttons/links or type into search/input boxes.\n"
                    "3. If multiple search results or products match and user wants options/comparison, use action='present_choices' with top 4 items (put URL in value).\n"
                    "4. If CAPTCHA or mandatory login appears, use action='wait_for_human'.\n"
                    "5. Set is_risky=true before payment, delete, or final form submission.\n"
                    "6. As soon as the user's goal is achieved on screen, immediately set action='done' with a clear summary in thought."
                )

                user_prompt = json.dumps({
                    "goal": goal,
                    "url": page.url,
                    "past_actions": history[-4:],
                    "user_choice": user_choice_data,
                    "elements": elements[:50]
                })

                completion = groq_client.chat.completions.create(
                    model="openai/gpt-oss-20b",
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    response_format={"type": "json_object"},
                    temperature=0.1,
                )

                decision = json.loads(completion.choices[0].message.content)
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
                        "summary": decision.get("thought", "Select an option:"),
                        "choices": decision.get("choices", [])
                    })
                    await pause_event.wait()
                    chosen = user_choice_data.get("value", "")
                    if chosen.startswith("http"):
                        await page.goto(chosen, wait_until="domcontentloaded", timeout=20000)
                        await asyncio.sleep(0.5)
                        await send_frame(ws, page, viewer_url)
                    history.append({"action": "user_selected", "value": chosen, "url": page.url})
                    continue

                if action == "wait_for_human" or decision.get("is_risky"):
                    pause_event.clear()
                    await ws.send_json({
                        "type": "pause",
                        "reason": "human_required" if action == "wait_for_human" else "risky_action",
                        "summary": decision.get("thought", "Action paused for user verification.")
                    })
                    await pause_event.wait()
                    if action == "wait_for_human":
                        await send_frame(ws, page, viewer_url)
                        history.append({"action": "human_verified", "url": page.url})
                        continue

                if action == "done":
                    await send_frame(ws, page, viewer_url)
                    await ws.send_json({
                        "type": "done",
                        "summary": decision.get("thought", "Goal completed."),
                        "url": page.url
                    })
                    break

                el_id = int(decision.get("element_id", 0) or 0)
                selector = f"[data-agent-id='{el_id}']"
                try:
                    if action == "click" and el_id > 0:
                        await page.click(selector, timeout=2500)
                    elif action == "type" and el_id > 0:
                        await page.fill(selector, decision.get("text", ""), timeout=2500)
                        await page.press(selector, "Enter")
                    elif action == "scroll":
                        await page.mouse.wheel(0, 600)
                    elif action == "go_back":
                        await page.go_back()

                    await asyncio.sleep(0.5)
                    await send_frame(ws, page, viewer_url)
                    history.append({"url": page.url, "action": action, "element_id": el_id})
                except Exception as e:
                    history.append({"url": page.url, "action": "error", "error": str(e)[:60]})

            await browser.close()
    except Exception as err:
        try:
            await ws.send_json({
                "type": "done",
                "summary": f"Agent stopped: {str(err)[:120]}",
                "url": ""
            })
        except Exception:
            pass
    finally:
        listener_task.cancel()
        if session:
            try:
                steel_client.sessions.release(session.id)
            except Exception:
                pass
