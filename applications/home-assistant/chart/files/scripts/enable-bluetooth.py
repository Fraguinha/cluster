import subprocess

subprocess.run(["hciconfig", "hci0", "up"], check=False)
