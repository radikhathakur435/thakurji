import os
import sys
import time
import json
import shutil
import math
import requests
import cloudinary
import cloudinary.uploader
from gradio_client import Client
from gradio_client.exceptions import AppError

# ---------- ENV ----------
# Fresh IP quota use karne ke liye token OFF (anonymous)
TOKEN = None

CLOUDINARY_CLOUD_NAME = os.environ.get("CLOUDINARY_CLOUD_NAME", "")
CLOUDINARY_API_KEY = os.environ.get("CLOUDINARY_API_KEY", "")
CLOUDINARY_API_SECRET = os.environ.get("CLOUDINARY_API_SECRET", "")
PROMPTS_URL = os.environ.get("PROMPTS_URL", "").strip()
RUN_ID = os.environ.get("RUN_ID", "run_unknown")

cloudinary.config(
    cloud_name=CLOUDINARY_CLOUD_NAME,
    api_key=CLOUDINARY_API_KEY,
    api_secret=CLOUDINARY_API_SECRET,
    secure=True,
)

# ---------- CONFIG ----------
WORKER_URL = "Lightricks/LTX-2.5"
SAVE_DIR = "generated_videos"
IMG_DIR = "input_images"
FAILED_FILE = "failed_prompts.json"
VIDEOS_PER_JOB = 1          # 1 job = 1 prompt = 1 fresh IP
DURATION = 5.0
MAX_RETRIES = 5
WAIT_SECONDS = 10

os.makedirs(SAVE_DIR, exist_ok=True)
os.makedirs(IMG_DIR, exist_ok=True)


# =========================================================
# 1. LOAD PROMPTS (Cloudinary JSON)
# =========================================================
def load_prompts():
    if PROMPTS_URL:
        print(f"⬇️ Prompts download: {PROMPTS_URL}")
        r = requests.get(PROMPTS_URL, timeout=60)
        r.raise_for_status()
        data = r.json()
        print(f"✅ {len(data)} prompts mile")
        return data

    if os.path.exists("prompts.txt"):
        with open("prompts.txt", "r", encoding="utf-8") as f:
            lines = [line.strip() for line in f if line.strip()]
        return [{"block_id": f"b{i+1:02d}", "ltx_prompt": p} for i, p in enumerate(lines)]

    print("❌ prompts.txt / PROMPTS_URL dono nahi mile!")
    return []


PROMPTS = load_prompts()


# =========================================================
# 2. CLIENT INIT
# =========================================================
def make_client():
    for attempt in range(1, 4):
        try:
            return Client(WORKER_URL, token=TOKEN) if TOKEN else Client(WORKER_URL)
        except Exception as e:
            print(f"❌ Client error try {attempt}/3: {str(e)[:120]}")
            time.sleep(10)
    raise RuntimeError("Client banane me fail ho gaya")


# =========================================================
# 3. IMAGE DOWNLOAD (Cloudinary URL → local file for LTX i2v)
# =========================================================
def download_image_for_i2v(block_id, image_url):
    """
    LTX-2.5 image_path param ko local file path chahiye.
    Cloudinary URL se download karke local path return karta hai.
    """
    if not image_url or not str(image_url).startswith("http"):
        print(f"   ⚠️ [{block_id}] koi image URL nahi — text-to-video fallback")
        return None

    local_img = os.path.join(IMG_DIR, f"img_{block_id}.jpg")
    try:
        print(f"   🖼️ [{block_id}] Downloading image for i2v...")
        print(f"      URL: {image_url[:100]}...")
        r = requests.get(image_url, stream=True, timeout=60)
        r.raise_for_status()
        with open(local_img, "wb") as f:
            for chunk in r.iter_content(8192):
                f.write(chunk)
        size_kb = os.path.getsize(local_img) / 1024
        if size_kb < 1:
            print(f"   ⚠️ [{block_id}] image file bahut chhoti ({size_kb:.2f} KB)")
            return None
        print(f"   ✅ [{block_id}] Image saved: {local_img} ({size_kb:.1f} KB)")
        return local_img
    except Exception as e:
        print(f"   ⚠️ [{block_id}] image download fail: {str(e)[:150]}")
        return None


# =========================================================
# 4. UPLOAD VIDEO TO CLOUDINARY
# =========================================================
def upload_to_cloudinary(local_path, block_id):
    public_id = f"clips/{RUN_ID}/video_{block_id}"
    result = cloudinary.uploader.upload(
        local_path,
        resource_type="video",
        public_id=public_id,
        overwrite=True,
    )
    return result["secure_url"]


# =========================================================
# 5. MAIN
# =========================================================
def main():
    machine_id = int(sys.argv[1]) if len(sys.argv) > 1 else 1

    if not PROMPTS:
        print("❌ prompts khali hai!")
        sys.exit(0)

    total_jobs = math.ceil(len(PROMPTS) / VIDEOS_PER_JOB)

    if machine_id < 1 or machine_id > total_jobs:
        print(f"❌ Job {machine_id} out of range (1-{total_jobs})")
        sys.exit(0)

    start_idx = (machine_id - 1) * VIDEOS_PER_JOB
    end_idx = min(start_idx + VIDEOS_PER_JOB, len(PROMPTS))
    my_prompts = PROMPTS[start_idx:end_idx]

    print(f"🔁 Job {machine_id}/{total_jobs} | Prompts: {len(my_prompts)} | RUN_ID: {RUN_ID}")

    # IP log for debugging
    try:
        ip = requests.get("https://api.ipify.org", timeout=10).text.strip()
        print(f"🌐 Job IP: {ip}")
    except Exception:
        pass

    client = make_client()
    video_count = 0
    failed_list = []

    for i, item in enumerate(my_prompts, 1):
        block_id = item.get("block_id", f"b{start_idx + i:02d}")
        prompt = item.get("ltx_prompt", "")
        image_url = item.get("avatar_image_url") or item.get("image_url")

        if not prompt:
            print(f"⚠️ {block_id}: prompt khali — skip")
            failed_list.append(item)
            continue

        print(f"\n🎬 Prompt {i}/{len(my_prompts)} — block: {block_id}")
        print(f"   Prompt preview: {prompt[:120]}...")

        # Image download for image-to-video
        image_path = download_image_for_i2v(block_id, image_url)
        if image_path:
            print(f"   🎯 Mode: IMAGE-TO-VIDEO (image_path set)")
        else:
            print(f"   🎯 Mode: TEXT-TO-VIDEO (no image)")

        success = False

        for attempt in range(1, MAX_RETRIES + 1):
            try:
                print(f"⏳ Try {attempt}/{MAX_RETRIES} — {DURATION}s at 768x512 (image_path={'SET' if image_path else 'None'})...")

                result = client.predict(
                    prompt=prompt,
                    image_path=image_path,        # 🔥 i2v: image_path = local image file
                    height=768,
                    width=512,
                    duration_s=DURATION,
                    seed=42,
                    decoder="conv",
                    auto_len=False,
                    randomize_seed=False,
                    do_enhance=False,
                    api_name="/run",
                )

                # LTX-2.5 returns: [video_data, enhanced_prompt, seed_used, length_generated]
                video_data = result[0] if isinstance(result, (list, tuple)) else result
                video_path = video_data["video"] if isinstance(video_data, dict) else video_data

                if not video_path or not os.path.exists(str(video_path)):
                    raise RuntimeError(f"Video path missing: {video_path}")

                filename = os.path.join(SAVE_DIR, f"video_{block_id}.mp4")
                shutil.copy(video_path, filename)
                video_count += 1
                print(f"🎉 Save: {filename}")

                # Cloudinary upload
                try:
                    url = upload_to_cloudinary(filename, block_id)
                    print(f"☁️ Cloudinary: {url}")
                except Exception as ce:
                    print(f"⚠️ Cloudinary upload fail ({block_id}): {str(ce)[:150]}")

                success = True
                break

            except AppError as e:
                err = str(e).lower()
                print(f"⚠️ AppError (Try {attempt}/{MAX_RETRIES}): {str(e)[:130]}")
                if "runs limit" in err or "quota" in err or "zerogpu" in err or "capacity" in err:
                    print("⏸️ Runs/Quota limit on this IP — next attempt...")
                if attempt < MAX_RETRIES:
                    time.sleep(WAIT_SECONDS)

            except Exception as e:
                print(f"❌ Error (Try {attempt}/{MAX_RETRIES}): {str(e)[:130]}")
                if attempt < MAX_RETRIES:
                    time.sleep(WAIT_SECONDS)

        if not success:
            print(f"⏭️ {block_id} 5 baar fail — skip, failed list me")
            failed_list.append(item)

        time.sleep(2)

    # ---------- SAVE FAILED PROMPTS ----------
    if failed_list:
        with open(FAILED_FILE, "w", encoding="utf-8") as f:
            json.dump(failed_list, f, ensure_ascii=False, indent=2)
        print(f"\n📝 {len(failed_list)} failed prompts saved in {FAILED_FILE}")

    print(f"\n✅ Job {machine_id} complete: {video_count}/{len(my_prompts)} videos")


if __name__ == "__main__":
    main()
