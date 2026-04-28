import requests

API_KEY = ""

image_url = "https://t3.ftcdn.net/jpg/01/37/79/84/360_F_137798498_yA16Tiw2Mg9KIe2VnliyYi49LVgDwOnl.jpg"

prompt = "Describe this image and tell if it is suitable for a travel website homepage"

response = requests.post(
    "https://api.openai.com/v1/responses",
    headers={
        "Authorization": f"Bearer {API_KEY}",
        "Content-Type": "application/json"
    },
    json={
        "model": "gpt-4.1-mini",
        "input": [
            {
                "role": "user",
                "content": [
                    {"type": "input_text", "text": prompt},
                    {"type": "input_image", "image_url": image_url}
                ]
            }
        ]
    }
)

print(response.json())