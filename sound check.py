import asyncio
import edge_tts

async def main():

    communicate = edge_tts.Communicate(
        "Hello everyone, this is Zahra Speaking. My name is Zahra and I am a phd student at Uppsala University.",
        "en-US-GuyNeural"
    )

    await communicate.save("test.mp3")

    print("SUCCESS")

asyncio.run(main())