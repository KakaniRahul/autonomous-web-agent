import json
from google.genai import types
from pydantic import BaseModel

class RouteClassification(BaseModel):
    category: str

class GoalCheck(BaseModel):
    is_achieved: bool
    reason: str

def classify_prompt(client, goal: str) -> str:
    prompt = f"""
    Classify this goal into ONE category:
    - research_lookup (searching info, news, weather, articles)
    - shopping_booking (buying products, flights, hotels, cart)
    - portal_forms (filling forms, government portals, applications)
    - account_messaging (login, email, chat, dashboard)
    - general_navigation (anything else)
    Goal: {goal}
    """
    res = client.models.generate_content(
        model="gemini-3.5-flash-lite",
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=RouteClassification,
        ),
    )
    return json.loads(res.text).get("category", "general_navigation")

def is_agent_stuck(history: list) -> bool:
    if len(history) < 3:
        return False
    last_three = [(h.get("url"), h.get("action"), h.get("element_id")) for h in history[-3:]]
    return last_three[0] == last_three[1] == last_three[2]

def verify_goal_achieved(client, goal: str, current_url: str, page_summary: str) -> tuple[bool, str]:
    prompt = f"""
    User Goal: {goal}
    Current URL: {current_url}
    Visible Elements Summary: {page_summary[:1500]}
    Has the user's actual goal been completely achieved? Return JSON.
    """
    res = client.models.generate_content(
        model="gemini-3.5-flash-lite",
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=GoalCheck,
        ),
    )
    data = json.loads(res.text)
    return data.get("is_achieved", True), data.get("reason", "")
