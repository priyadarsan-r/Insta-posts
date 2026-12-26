"""Temporary: upload a test video the way the bot does. Nothing is ever published."""
import os
import reel_publish as p

url = p._cover_url("cover.jpg")
print("CHECK cover address:", bool(url))
print("CHECK ready with cover:", bool(p.prepare_direct("final_reel.mp4", "Upload check", url)))
