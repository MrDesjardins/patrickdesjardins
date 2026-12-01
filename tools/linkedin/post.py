import os
import sys
from typing import Any

import requests
from dotenv import load_dotenv

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from auth import resolve_access_token  # noqa: E402
from history import History  # noqa: E402

from social_common import (  # noqa: E402
    SCRIPT_DIR,
    build_post_url,
    format_category_hashtag,
    generate_gemini_text,
    get_social_content_kind,
    post_target_date_iso,
    resolve_social_image,
    strip_mdx,
    wait_for_blog_post_to_be_available,
)

load_dotenv(os.path.join(SCRIPT_DIR, "../.env"))


def generate_linkedin_text(title: str, body_text: str) -> str:
    prompt = f"""You are a LinkedIn content writer for a software engineering blog.
Write a LinkedIn post for the article titled "{title}".
Rules:
- 2-3 sentences maximum
- One key insight or takeaway, no fluff
- Professional but conversational tone
- Write in first person singular ("I"), never "we" or "our" — this is a personal blog, not a company
- Do NOT include a URL
- End with 2-3 relevant hashtags on their own line
- Do not make it cringe or clickbaity
- Never use this character: —
- Invite the reader to check out the article

Article content:
{body_text[:4000]}
"""
    return generate_gemini_text(prompt, purpose="LinkedIn post")


def generate_philosophy_linkedin_text(
    title: str, body_text: str, category_hashtag: str | None
) -> str:
    hashtag_line = category_hashtag or "#philosophy"
    prompt = f"""You are a LinkedIn content writer for a philosophical essay.
Write a LinkedIn post for the philosophical essay titled "{title}".
Rules:
- 1-2 sentences maximum
- Explicitly call it a philosophical essay
- Briefly describe the essay's topic in 1-2 concise sentences
- Professional but conversational tone
- Write in first person singular ("I"), never "we" or "our" — this is a personal blog, not a company
- Do NOT include a URL
- End with exactly this hashtag on its own line: {hashtag_line}
- Do not make it cringe or clickbaity
- Never use this character: —

Essay content:
{body_text[:4000]}
"""
    return generate_gemini_text(prompt, purpose="LinkedIn post")


def upload_image_to_linkedin(image_path: str, person_id: str, token: str) -> str:
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "X-Restli-Protocol-Version": "2.0.0",
    }
    register_payload = {
        "registerUploadRequest": {
            "recipes": ["urn:li:digitalmediaRecipe:feedshare-image"],
            "owner": f"urn:li:person:{person_id}",
            "serviceRelationships": [
                {
                    "relationshipType": "OWNER",
                    "identifier": "urn:li:userGeneratedContent",
                }
            ],
        }
    }
    response = requests.post(
        "https://api.linkedin.com/v2/assets?action=registerUpload",
        headers=headers,
        json=register_payload,
        timeout=30,
    )
    response.raise_for_status()
    data = response.json()
    upload_url = data["value"]["uploadMechanism"][
        "com.linkedin.digitalmedia.uploading.MediaUploadHttpRequest"
    ]["uploadUrl"]
    asset = data["value"]["asset"]

    with open(image_path, "rb") as file_handle:
        put_response = requests.put(
            upload_url,
            headers={"Authorization": f"Bearer {token}"},
            data=file_handle.read(),
            timeout=60,
        )
        put_response.raise_for_status()

    print(f"Uploaded image to LinkedIn asset: {asset}")
    return asset


def post_to_linkedin(
    text: str, slug: str, token: str, asset_urn: str | None = None
) -> str:
    person_id = os.environ["LINKEDIN_PERSON_ID"]
    url = build_post_url(slug)
    if get_social_content_kind() == "philosophy":
        full_text = f"{text}\n\n{url}"
    else:
        full_text = f"New blog post: {url}\n\n{text}"
    share_content: dict[str, Any] = {
        "shareCommentary": {"text": full_text},
        "shareMediaCategory": "IMAGE" if asset_urn else "NONE",
    }
    if asset_urn:
        share_content["media"] = [{"status": "READY", "media": asset_urn}]
    payload = {
        "author": f"urn:li:person:{person_id}",
        "lifecycleState": "PUBLISHED",
        "specificContent": {"com.linkedin.ugc.ShareContent": share_content},
        "visibility": {"com.linkedin.ugc.MemberNetworkVisibility": "PUBLIC"},
    }
    response = requests.post(
        "https://api.linkedin.com/v2/ugcPosts",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "X-Restli-Protocol-Version": "2.0.0",
        },
        json=payload,
        timeout=30,
    )
    response.raise_for_status()
    post_id = response.headers.get("X-RestLi-Id") or response.json().get("id")
    if not post_id:
        raise RuntimeError("LinkedIn accepted the request without a post ID; reconcile posting history")
    print(f"Posted to LinkedIn: {post_id}")
    return post_id


def publish_article(title, slug, content, frontmatter, access_token, history):
    # Fail before spending Gemini/image work, and leave unavailable articles pending.
    wait_for_blog_post_to_be_available(title, slug, "LINKEDIN")
    print(f"Posting pending article: {title} ({slug})")
    body = strip_mdx(content)
    if get_social_content_kind() == "philosophy":
        linkedin_text = generate_philosophy_linkedin_text(title, body, format_category_hashtag(frontmatter))
    else:
        linkedin_text = generate_linkedin_text(title, body)
    asset_urn = None
    image_path = resolve_social_image(title=title, slug=slug, content=content, frontmatter=frontmatter)
    if image_path:
        try:
            asset_urn = upload_image_to_linkedin(image_path, os.environ["LINKEDIN_PERSON_ID"], access_token)
        except requests.HTTPError:
            print("Image upload failed; falling back to text-only post")
    key = f"{get_social_content_kind()}/{slug}"
    history.data["posts"][key] = {"status": "sending"}
    history.save()  # Do not send unless the reservation is durably saved.
    try:
        post_id = post_to_linkedin(linkedin_text, slug, access_token, asset_urn=asset_urn)
    except requests.HTTPError as error:
        # These responses definitively reject the request. Timeouts/5xx may not.
        if error.response.status_code in (400, 401, 403, 404, 422, 429):
            del history.data["posts"][key]
            history.save()
        raise
    history.data["posts"][key] = {"status": "published", "id": post_id}
    history.save()


def main():
    required_vars = ["GEMINI_API_KEY", "LINKEDIN_PERSON_ID"]
    missing = [var_name for var_name in required_vars if not os.environ.get(var_name)]
    access_token = resolve_access_token()
    if not access_token:
        missing.append("LINKEDIN_ACCESS_TOKEN (or LINKEDIN_REFRESH_TOKEN + client credentials)")
    if missing:
        print(f"Error: Missing required environment variables: {', '.join(missing)}")
        sys.exit(1)
    assert access_token is not None

    history = History()
    pending = history.pending(
        get_social_content_kind(), post_target_date_iso("LINKEDIN_POST_DATE_TZ"),
        exact_date=bool(os.environ.get("SOCIAL_POST_DATE_OVERRIDE")),
    )
    for _, slug, title, content, frontmatter in pending:
        publish_article(title, slug, content, frontmatter, access_token, history)
    print(f"LinkedIn catch-up complete: {len(pending)} article(s) published.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (requests.RequestException, RuntimeError, ValueError) as error:
        print(f"::error::LinkedIn publishing failed: {error}")
        print("For expired credentials run: uv run --directory tools python linkedin/rotate_token.py")
        sys.exit(1)
