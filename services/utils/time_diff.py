from datetime import datetime, timezone
import requests
import time as time_module

def time_diff(data, long_access_token, wait_second=20):
    """Calculate time difference between now and last message"""
    try:
        sender_id = data["messaging"][0]["sender"]["id"]
        user_id = data["id"]
        
        url = f"https://graph.instagram.com/v24.0/{user_id}/conversations"
        payload = {
            "platform": "instagram",
            "fields": "messages{created_time,from,message,reactions,shares,attachment,reply,story,reply_to}",
            "access_token": long_access_token,
            "user_id": sender_id
        }

        time_module.sleep(wait_second)

        second = requests.get(url, params=payload)
        second = second.json()

        latest_msg = second["data"][0]["messages"]["data"][0]
        chat_time = latest_msg["created_time"]
        then = datetime.strptime(chat_time, "%Y-%m-%dT%H:%M:%S%z")
        now = datetime.now(timezone.utc)

        diff = (now - then).total_seconds()
        # print(f"[LOG] Time diff: {diff}s")

        return diff
        
    except Exception as e:
        print(f"[ERROR] Error in time_diff: {e}")
        return 9999