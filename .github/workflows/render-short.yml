name: Render Vertical Short

on:
  repository_dispatch:
    types: [build_video]
  workflow_dispatch:

jobs:
  render:
    runs-on: ubuntu-latest
    steps:
      - name: Checkout repository
        uses: actions/checkout@v4

      - name: Set up Python
        uses: actions/setup-python@v5
        with:
          python-version: "3.11"

      - name: Install FFmpeg and fonts
        run: |
          sudo apt-get update
          sudo apt-get install -y ffmpeg fonts-dejavu-core

      - name: Install Python dependencies
        run: |
          pip install --upgrade pip
          pip install "edge-tts>=6.1.12" "requests>=2.31.0" "pillow>=10.0.0" "gTTS>=2.5.0"

      - name: Save dispatch payload
        env:
          PAYLOAD_JSON: ${{ toJson(github.event.client_payload) }}
        run: |
          mkdir -p work
          printf '%s\n' "$PAYLOAD_JSON" > work/payload.json
          cat work/payload.json

      - name: Render vertical video
        env:
          PYTHONPATH: scripts
          RANVIK_API_KEY: ${{ secrets.RANVIK_API_KEY }}
          RANVIK_VIDEO_MODEL: "luma-ray-32"
          LUMA_RESOLUTION: "360p"
          LUMA_DURATION: "5s"
          RANVIK_AI_SCENES: "1"
        run: |
          python3 scripts/render_video.py work/payload.json work/output.mp4
          ls -lh work/output.mp4

      - name: Send rendered video to Telegram
        env:
          TELEGRAM_BOT_TOKEN: ${{ secrets.TELEGRAM_BOT_TOKEN }}
          TELEGRAM_CHAT_ID: ${{ secrets.TELEGRAM_CHAT_ID }}
        run: python3 scripts/send_telegram.py work/output.mp4 work/payload.json
