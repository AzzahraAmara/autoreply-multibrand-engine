import requests

processed_story_mentions = set()

def story_mention(data, long_access_token):
    """Handle story mentions"""
    try:
        messaging = data["messaging"][0]
        mid = messaging["message"]["mid"]
        recipient_id = messaging["sender"]["id"]

        # Prevent duplicate reply
        if mid in processed_story_mentions:
            print("[LOG] Duplicate story mention skipped")
            return

        processed_story_mentions.add(mid)

        text = "Terima kasih sudah mention kami di IG Story Anda 😊 Jika ada informasi tambahan atau kendala, silakan chat di sini ya!"

        url = "https://graph.instagram.com/v24.0/me/messages"

        headers = {
            "Authorization": f"Bearer {long_access_token}",
            "Content-Type": "application/json"
        }

        # Send message
        body = {
            "recipient": {"id": recipient_id},
            "message": {"text": text}
        }

        requests.post(url, headers=headers, json=body, timeout=10)

        # React to story mention
        react_body = {
            "recipient": {"id": recipient_id},
            "message": {
                "mid": mid,
                "reaction": "love"
            }
        }

        requests.post(url, headers=headers, json=react_body, timeout=10)

        print("[LOG] Story mention replied + reacted")

    except Exception as e:
        print(f"[ERROR] Error in story_mention: {e}")