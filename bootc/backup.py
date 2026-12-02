#!/usr/bin/env python3

import argparse
import subprocess
import yaml # pip install PyYAML

BACKUPS = {
    "web": [
        "forgejo",
    ],
    "game": [
        "minecraft",
    ],
}

def run(cmds, user="core"):
    subprocess.run(["ssh", f"{user}@{cfg["core"]["hostname"]}.local", ";".join(cmds)], check=True)

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--restore", action="store_true", help="restore <file> instead of saving to it")
    parser.add_argument("file", type=str)
    args = parser.parse_args()
    cfg = yaml.safe_load(open("bootc/config.yaml"))

    # stop pods
    print("Stopping pods...")
    run([
        f"sudo systemctl --machine={user}@.host --user stop " + " ".join(f"{user}-{img}" for img in BACKUPS[user])
        for user in BACKUPS
    ])

    if args.restore:
        # scp and unzip
        subprocess.run(["scp", args.file, f"core@{cfg["core"]["hostname"]}.local:~/data.zip"], check=True)
        run([
            "sudo rm -rf " + " ".join([
                " ".join([f"{cfg["core"]["data_dir"]}/{user}/{img}" for img in BACKUPS[user]])
                for user in BACKUPS
            ]),
            f"unzip data.zip -d {cfg["core"]["data_dir"]}",
            "rm data.zip",
        ])

        # fix permissions
        run([f"cd {cfg["core"]["data_dir"]}"] + [
            f"sudo chown -R {user}:{user} " + " ".join([f"{user}/{img}" for img in BACKUPS[user]])
            for user in BACKUPS
        ])
    else:
        # zip and scp
        run([
            f"cd {cfg["core"]["data_dir"]}",
            f"sudo zip -FS -r /var/mnt/stash/data.zip " + " ".join([
                " ".join([f"{user}/{img}" for img in BACKUPS[user]])
                for user in BACKUPS
            ]),
        ])
        subprocess.run(["scp", f"core@{cfg["core"]["hostname"]}.local:/var/mnt/stash/data.zip", args.file], check=True)

    # restart pods
    print("Restarting pods...")
    run([
        f"sudo systemctl --machine={user}@.host --user restart " + " ".join(f"{user}-{img}" for img in BACKUPS[user])
        for user in BACKUPS
    ])
