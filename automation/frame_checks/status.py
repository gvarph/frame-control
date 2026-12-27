"""Check the app's basic status against SteamOS without returning personal data."""
from pathlib import Path

build = next((line.split('=', 1)[1].strip('"') for line in Path('/etc/os-release').read_text().splitlines()
              if line.startswith('BUILD_ID=')), None)
sample = api['status'](basic=True)
if not build or sample['os']['build'] != build:
    raise SystemExit(1)
if not (sample['battery'] and sample['memory'] and sample['disk']['home'] and sample['services']['steamvr']):
    raise SystemExit(2)
print(f'SteamOS {build}, battery {sample["battery"]["percent"]}% ({sample["battery"]["status"]})')
