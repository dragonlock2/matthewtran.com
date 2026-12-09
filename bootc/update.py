#!/usr/bin/env python3

import argparse
import base64
import json
import secrets
import subprocess
import time
import yaml # pip install PyYAML
from pathlib import Path

"""
The bootc image and root podman image store are considered readable by non-root
users. Do not store secrets in them. Service images are considered secure as
only the core user pulls them.
"""

IMAGE_PREFIX = "matt"
REGISTRY_PORT = 5001

UIDS = { # defines users
    "core"   : 1000, # admin
    "web"    : 1001,
    "crypto" : 1002,
    "game"   : 1003,
    "nas"    : 1004,
    "tv"     : 1005,
    # NOTE do not change/reuse IDs w/o full wipe
}

IMAGES = { # defines services per user
    "web": {
        "website": {
            "ports": ["80:80", "443:443"],
            "caps": ["CAP_CHOWN", "CAP_DAC_OVERRIDE", "CAP_NET_BIND_SERVICE", "CAP_SETGID", "CAP_SETUID"],
        },
        "forgejo": {
            "ports": ["2222:22"],
            "caps": ["CAP_CHOWN", "CAP_DAC_OVERRIDE", "CAP_FOWNER", "CAP_NET_BIND_SERVICE", "CAP_SETGID", "CAP_SETUID", "CAP_SYS_CHROOT"],
        },
    },
    "crypto": {
        "monerod": {
            "ports": ["18080:18080", "18081:18081"],
            "caps": [],
        },
        "p2pool": {
            "ports": ["3333:3333", "37888:37888", "37889:37889"],
            "caps": [],
        },
    },
    "game": {
        "minecraft": {
            "ports": ["25565:25565"],
            "caps": [],
        },
    },
    "nas": {
        "samba": {
            "ports": ["445:445"],
            "caps": ["CAP_NET_BIND_SERVICE", "CAP_SETGID", "CAP_SETUID"],
        },
    },
}

LIMITS = {
    # systemd-cgtop user.slice
    "web":    ("400%",  "4G",  "16G"), # CPU (%), RAM (G), storage (G)
    "crypto": ("400%",  "8G", "256G"),
    "game":   ("200%", "16G",  "16G"),
    "nas":    ("200%",  "8G",   "1G"),
}

class Registry:
    @staticmethod
    def generate_keys(cfg):
        cert_dir = Path("bootc/certs")
        cert_dir.mkdir(exist_ok=True)
        if not (cert_dir / "domain.key").exists():
            subprocess.check_output(["openssl", "req",
                "-newkey", "rsa:4096", "-nodes", "-sha256", "-keyout", str(cert_dir / "domain.key"),
                "-addext", f"subjectAltName = DNS:{cfg["core"]["registry"]}",
                "-subj", f"/CN={cfg["core"]["registry"]}",
                "-x509", "-days", "36500", "-out", str(cert_dir / "domain.crt"),
            ])
        if not (cert_dir / "pass.txt").exists():
            password = secrets.token_urlsafe(32)
            (cert_dir / "pass.txt").write_text(password)
            (cert_dir / "htpasswd").write_bytes(subprocess.check_output(["htpasswd", "-bnB", "core", password]))
            (cert_dir / "auth.json").write_text(json.dumps({
                "auths": {
                    f"{cfg["core"]["registry"]}:{REGISTRY_PORT}": {
                        "auth": base64.b64encode(f"core:{password}".encode("utf-8")).decode("utf-8")
                    }
                }
            }, indent=4))

    def build(self, user, image):
        if user is None:
            tag = f"{IMAGE_PREFIX}-{image}"
            subprocess.run(["podman", "build", "--tag", tag, f"{image}"], check=True)
        else:
            tag = f"{IMAGE_PREFIX}-{user}-{image}"
            subprocess.run(["podman", "build", "--tag", tag, f"{user}/{image}"], check=True)
        subprocess.run(["podman", "push", "--authfile=bootc/certs/auth.json", "--tls-verify=false",
            tag, f"{cfg["core"]["registry"]}:{REGISTRY_PORT}/{tag}"], check=True)

    def __enter__(self):
        self.generate_keys(cfg)
        subprocess.check_output(["podman", "volume", "create", "--ignore", f"{IMAGE_PREFIX}-registry"])
        subprocess.check_output(["podman", "run", "--rm", "-d",
            "-p", f"{REGISTRY_PORT}:5000",
            "-v", f"{IMAGE_PREFIX}-registry:/var/lib/registry",
            "-v", "./bootc/certs:/certs:ro",
            "-e", "REGISTRY_HTTP_ADDR=0.0.0.0:5000",
            "-e", "REGISTRY_HTTP_TLS_CERTIFICATE=/certs/domain.crt",
            "-e", "REGISTRY_HTTP_TLS_KEY=/certs/domain.key",
            "-e", "REGISTRY_AUTH=htpasswd",
            "-e", "REGISTRY_AUTH_HTPASSWD_REALM=You Shall Not Pass",
            "-e", "REGISTRY_AUTH_HTPASSWD_PATH=/certs/htpasswd",
            "--name", f"{IMAGE_PREFIX}-registry", "registry",
        ])
        if not args.fast and not args.apps:
            subprocess.run(["podman", "image", "prune", "-af"], check=True)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        subprocess.check_output(["podman", "stop", f"{IMAGE_PREFIX}-registry"])

def generate_bootc_base(cf):
    # base packages
    cf.extend([
        "FROM --platform=linux/amd64 quay.io/fedora/fedora-bootc:latest",
        "RUN dnf install -y " + " ".join([
            "htop", # admin tools
            "pciutils",
            "tmux",
            "usbutils",
            "vim",
            "zip",
            "avahi-tools", # mdns
            "gdisk", # mdadm
            "alsa-utils", # gui
            "flatpak",
            "sway",
        ]) + " && dnf clean all",
        "RUN rm -rf /run/dnf /var/log/* /var/cache/* /var/lib/dnf /var/lib/authselect/checksum " +
            "/run/selinux-policy /var/lib/AccountsService /var/lib/alsa /var/lib/flatpak /var/lib/geoclue",
    ])
    cf.append("RUN " + " && ".join([
        "systemctl mask bootc-fetch-apply-updates.timer", # disable bootc auto update
        "echo \"net.ipv4.ip_unprivileged_port_start=80\" > /etc/sysctl.d/99-unprivileged-ports.conf", # allow port access
    ]))

    # set hostname (no writing to /etc/hostname in podman and no hostnamectl D:)
    Path("bootc/build/tmp/hostname.conf").write_text("\n".join([
        f"f+ /etc/hostname 0644 root root - {cfg["core"]["hostname"]}",
    ]))

    # mount /boot (fixing from CoreOS)
    Path("bootc/build/serv/boot.mount").write_text("\n".join([
        "[Unit]",
        "Description=bootc mount for /boot",
        "Before=local-fs.target",
        r"Requires=systemd-fsck@dev-disk-by\x2dpartlabel-boot.service",
        r"After=systemd-fsck@dev-disk-by\x2dpartlabel-boot.service",
        "[Mount]",
        "What=/dev/disk/by-partlabel/boot",
        "Where=/boot",
        "Options=ro,nodev,nosuid",
    ]))

def generate_bootc_users(cf):
    # create users
    keys = "\n".join(cfg["core"]["ssh_keys"]).encode("utf-8")
    Path("bootc/build/tmp/home.conf").write_text("\n".join([
        l for user in UIDS for l in
        [
            # NOTE home directory stays if user removed
            f"d /var/home/{user} 0700 {user} {user} - -",
            f"d /var/home/{user}/.ssh 0755 {user} {user} - -",
            f"f+~ /var/home/{user}/.ssh/authorized_keys 0644 {user} {user} - {base64.b64encode(keys).decode("utf-8")}",
            *([
                # autolaunch gui, mod+shift+e to exit
                f"f+~ /var/home/{user}/.bash_profile 0644 {user} {user} - {base64.b64encode("\n".join([
                    "if [ \"$(tty)\" = \"/dev/pts/0\" ]; then",
                    "    kmscon-launch-gui sway",
                    "fi",
                ]).encode("utf-8")).decode("utf-8")}"
            ] if user == "tv" else [])
        ]
    ]))
    cf.append("RUN " + " && ".join([" && ".join([
        f"groupadd -g {UIDS[user]} {user}",
        f"useradd -u {UIDS[user]} -g {UIDS[user]} -m -d /var/home/{user} -s /bin/bash {user}",
        f"rm -rf /var/home/{user}", # tmpfiles.d will create
    ]) for user in UIDS]))

    # user-specific modifications
    cf.append("RUN " + " && ".join([
        f"usermod -aG wheel,{",".join(UIDS.keys())} core", # core gets sudo and folder access
        "echo \"%wheel ALL=(ALL) NOPASSWD: ALL\" > /etc/sudoers.d/core-sudo-group",
        f"echo tv:{cfg["core"]["tv_passwd"]} | chpasswd", # tv gets (weak) password
        "echo \"DenyUsers tv\" >> /etc/ssh/sshd_config.d/99-deny-tv.conf",
        "sed -i \"1iauth required pam_wheel.so use_uid\" /etc/pam.d/su",
        "authselect enable-feature with-faillock",
        "rm /var/lib/authselect/checksum",
    ]))

    # silence linter
    Path("bootc/build/users.conf").write_text("\n".join([
        f"u {user} {UIDS[user]} \"\" /var/home/{user} /bin/bash"
        for user in UIDS
    ]))
    cf.append("COPY build/users.conf /usr/lib/sysusers.d")

    # enable linger
    Path("bootc/build/tmp/linger.conf").write_text("\n".join([
        # NOTE no issues when file stays if user removed
        f"f+ /var/lib/systemd/linger/{user} 0644 root root - -"
        for user in UIDS if user != "tv"
    ]))

    # image update support
    up = []
    for user in IMAGES:
        for img in IMAGES[user]:
            up.extend([
                "ExecStart=/usr/sbin/runuser -u core -- skopeo copy" +
                    f" docker://{cfg["core"]["registry"]}:5001/{IMAGE_PREFIX}-{user}-{img}:latest" +
                    f" oci:/var/lib/imagestore/{user}:{img}:latest",
                f"ExecStart=/usr/sbin/runuser -u {user} -- podman pull oci:/var/lib/imagestore/{user}:{img}:latest",
            ])
        up.extend([
            f"ExecStart=/usr/sbin/runuser -u {user} -- podman image prune -f",
            f"ExecStart=/usr/bin/systemctl --machine={user}@.host --user restart --no-block {user}-pod " +
                " ".join(f"{user}-{img}" for img in IMAGES[user]),
        ])
    Path("bootc/build/tmp/imagestore.conf").write_text("\n".join([
        # NOTE image store stays if user removed
        f"d /var/lib/imagestore/{user} 0750 core {user} - -"
        for user in IMAGES
    ]))
    Path(f"bootc/build/serv/{IMAGE_PREFIX}-update.service").write_text("\n".join([
        "[Unit]",
        f"Description=Update {IMAGE_PREFIX}-* images",
        f"Wants=network-online.target {" ".join(f"user@{UIDS[user]}.service" for user in IMAGES)}",
        f"After=network-online.target {" ".join(f"user@{UIDS[user]}.service" for user in IMAGES)}",
        f"ConditionPathExists=!/var/lib/{IMAGE_PREFIX}-update.stamp",
        "[Service]",
        "Type=oneshot",
        "RemainAfterExit=yes",
        *up,
        f"ExecStart=touch /var/lib/{IMAGE_PREFIX}-update.stamp",
        "[Install]",
        "WantedBy=multi-user.target",
    ]))

def generate_bootc_quadlets(cf):
    # create data directories
    data_dir = [f"d {cfg["core"]["data_dir"]} 0755 root root - -"]
    for user in IMAGES:
        data_dir.append(f"d {cfg["core"]["data_dir"]}/{user} 0770 {user} {user} - -")
        for img in IMAGES[user]:
            data_dir.append(f"d {cfg["core"]["data_dir"]}/{user}/{img} 0755 {user} {user} - -")
    for mnt in cfg["nas"]["mounts"].values():
        data_dir.append(f"d {mnt}/share 0770 nas nas - -")
    Path("bootc/build/tmp/data_dir.conf").write_text("\n".join(data_dir)) # NOTE folders stay if user removed

    # create pods
    for user in IMAGES:
        Path(f"bootc/build/quad/{UIDS[user]}").mkdir(parents=True, exist_ok=True)
        Path(f"bootc/build/quad/{UIDS[user]}/{user}.pod").write_text("\n".join([
            "[Pod]",
            *[f"PublishPort={p}" for p in sum((IMAGES[user][img]["ports"] for img in IMAGES[user]), [])],
        ]))

    # create containers
    for user in IMAGES:
        for img in IMAGES[user]:
            vols = [f"Volume={cfg["core"]["data_dir"]}/{user}/{img}:/data:Z"]
            if user == "nas":
                vols.extend([
                    f"Volume={mnt_dir}/share:/mnt/{mnt}:Z"
                    for mnt, mnt_dir in cfg["nas"]["mounts"].items()
                ])
            Path(f"bootc/build/quad/{UIDS[user]}/{user}-{img}.container").write_text("\n".join([
                "[Container]",
                f"ContainerName={img}",
                f"Image={img}:latest",
                "Pull=never",
                f"Pod={user}.pod",
                "DropCapability=all",
                *[f"AddCapability={c}" for c in IMAGES[user][img]["caps"]],
                "NoNewPrivileges=true",
                *vols,
                "[Install]",
                "WantedBy=default.target",
            ]))
    cf.append("COPY build/quad/ /etc/containers/systemd/users/") # /usr/share applies to all users...

    # set limits
    for user in IMAGES:
        Path(f"bootc/build/serv/user-{UIDS[user]}.slice.d").mkdir(parents=True, exist_ok=True)
        Path(f"bootc/build/serv/user-{UIDS[user]}.slice.d/50-limits.conf").write_text("\n".join([
            "[Slice]",
            "TasksMax=256", # cat /sys/fs/cgroup/user.slice/user-<id>.slice/pids.peak
            f"CPUQuota={LIMITS[user][0]}",
            f"MemoryHigh={LIMITS[user][1]}",
            f"MemoryMax={float(LIMITS[user][1][:-1]) * 1.25}G", # trigger OOM at 25% over
        ]))
    Path("bootc/build/etc").mkdir(parents=True, exist_ok=True)
    Path("bootc/build/etc/projects").write_text("\n".join([
        f"{UIDS[user]}:/var/home/{user}\n{10000 + UIDS[user]}:{cfg["core"]["data_dir"]}/{user}"
        for user in IMAGES
    ]))
    Path("bootc/build/etc/projid").write_text("\n".join([
        f"{user}_home:{UIDS[user]}\n{user}_data:{10000 + UIDS[user]}"
        for user in IMAGES
    ]))
    Path("bootc/build/serv/xfs-update.service").write_text("\n".join([
        "[Unit]",
        "Description=Update XFS quotas",
        "Requires=systemd-tmpfiles-setup.service",
        "After=systemd-tmpfiles-setup.service",
        "Before=systemd-user-sessions.service",
        "[Service]",
        "Type=oneshot",
        "RemainAfterExit=yes",
        *[l for user in IMAGES for l in [
            f"ExecStart=/bin/sh -c \"if [ $(xfs_io -r -c lsproj /var/home/{user} | awk '{{print $3}}') != '{UIDS[user]}' ]; " +
                f"then xfs_quota -x -c 'project -s {user}_home'; fi\"",
            f"ExecStart=/bin/sh -c \"if [ $(xfs_io -r -c lsproj {cfg["core"]["data_dir"]}/{user} | awk '{{print $3}}') != '{10000 + UIDS[user]}' ]; " +
                f"then xfs_quota -x -c 'project -s {user}_data'; fi\"",
            f"ExecStart=xfs_quota -x -c 'limit -p bhard=8G {user}_home' /var",
            f"ExecStart=/bin/sh -c \"xfs_quota -x -c 'limit -p bhard={LIMITS[user][2]} {user}_data' $(findmnt -T {cfg["core"]["data_dir"]} -no TARGET)\"",
        ]],
        "[Install]",
        "WantedBy=multi-user.target",
    ]))
    cf.append("COPY build/etc/ /etc/")

def generate_bootc_misc(cf):
    # time machine
    for mnt in cfg["nas"]["mounts"]:
        Path(f"bootc/build/nas-tm-{mnt}.service").write_text("\n".join([
            "<?xml version=\"1.0\" standalone='no'?>",
            "<!DOCTYPE service-group SYSTEM \"avahi-service.dtd\">",
            "<service-group>",
            f"  <name replace-wildcards=\"yes\">%h - {mnt}</name>",
            "  <service>",
            "    <type>_smb._tcp</type>",
            "    <port>445</port>",
            "  </service>",
            "  <service>",
            "    <type>_adisk._tcp</type>",
            f"    <txt-record>dk0=adVN={mnt},adVF=0x82</txt-record>",
            "    <txt-record>sys=waMa=0,adVF=0x100</txt-record>",
            "  </service>",
            "</service-group>",
        ]))
        cf.append(f"COPY build/nas-tm-{mnt}.service /etc/avahi/services")

    # tv flatpak packages
    Path("bootc/build/serv/tv-update.service").write_text("\n".join([
        "[Unit]",
        "Description=Update tv flatpak packages",
        "Wants=network-online.target",
        "After=network-online.target",
        "[Service]",
        "User=tv",
        "Type=oneshot",
        "ExecStart=/usr/bin/flatpak remote-add -u --if-not-exists flathub https://dl.flathub.org/repo/flathub.flatpakrepo",
        "ExecStart=/usr/bin/flatpak install -u --or-update -y --noninteractive " + " ".join([
            "com.brave.Browser",
            "org.mozilla.firefox",
            "com.valvesoftware.SteamLink",
        ]),
    ]))
    Path("bootc/build/serv/tv-update.timer").write_text("\n".join([
        "[Unit]",
        "Description=Update tv flatpak packages timer",
        "[Timer]",
        "OnBootSec=0",
        "OnUnitActiveSec=24h",
        "RandomizedDelaySec=15m",
        "[Install]",
        "WantedBy=timers.target",
    ]))

def generate_bootc():
    cf = []
    generate_bootc_base(cf)
    generate_bootc_users(cf)
    generate_bootc_quadlets(cf)
    generate_bootc_misc(cf)
    cf.append(f"COPY build/tmp/ /usr/lib/tmpfiles.d/")
    cf.append(f"COPY build/serv/ /usr/lib/systemd/system/")
    cf.append(f"RUN systemctl enable {IMAGE_PREFIX}-update.service xfs-update.service tv-update.timer")
    cf.append("RUN bootc container lint --fatal-warnings")
    Path("bootc/Containerfile").write_text("\n".join(cf))

def generate_apps():
    # web/website
    Path("web/website/discord.txt").write_text(cfg["website"]["discord_hook"])

    # web/forgejo
    Path("web/forgejo/entry.sh").write_text("\n".join([
        "#!/bin/sh",
        "/usr/bin/entrypoint &",
        "PID=$!",
        "until curl localhost:3000/api/v1/version >/dev/null 2>&1; do",
        "  sleep 1",
        "done",
        f"if ! su-exec git forgejo admin user list --admin | grep {cfg["forgejo"]["user"]}; then",
        "  su-exec git forgejo admin user create --admin --must-change-password=false --email \"matthewlamtran@berkeley.edu\"" +
            f" --username \"{cfg["forgejo"]["user"]}\" --password \"{cfg["forgejo"]["pass"]}\"",
        "fi",
        "wait $PID",
    ]))

    # game/minecraft
    Path("game/minecraft/server.properties").write_text(
        Path("game/minecraft/server.default").read_text() +
        f"level-name=/data/{cfg["minecraft"]["world"]}\n")

    # nas/samba
    Path("nas/samba/Containerfile").write_text(
        Path("nas/samba/Containerfile.template").read_text() + "\n".join([
            l for user in cfg["nas"]["users"] for l in [
            f"RUN useradd -M -s /bin/false {user}",
            f"RUN echo \"{cfg["nas"]["users"][user]}\\n{cfg["nas"]["users"][user]}\\n\" | pdbedit -s smb.conf -a {user}",
        ]]))
    Path("nas/samba/smb.conf").write_text(
        Path("nas/samba/smb.conf.template").read_text() + "\n".join([
            l for mnt in cfg["nas"]["mounts"] for l in [
            f"[{mnt}]",
            f"path = /mnt/{mnt}\n",
        ]]))

def update():
    run = lambda cmds, user="core": subprocess.run(["ssh", f"{user}@{cfg["core"]["hostname"]}.local", ";".join(cmds)], check=True)
    ping = lambda: subprocess.run(["ping", "-c", "1", f"{cfg["core"]["hostname"]}.local"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
    stamp = lambda: subprocess.run(["ssh", f"core@{cfg["core"]["hostname"]}.local", f"test -f /var/lib/{IMAGE_PREFIX}-update.stamp"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
    if args.provision:
        print("Waiting for server up...")
        while not ping():
            time.sleep(1.0)
        print("Waiting for update done...")
        while not stamp():
            time.sleep(1.0)
    else:
        if args.apps:
            run([
                f"sudo rm /var/lib/{IMAGE_PREFIX}-update.stamp",
                f"sudo systemctl restart --no-block {IMAGE_PREFIX}-update.service",
            ])
        else: # default/fast
            print("Doing upgrade...")
            run([
                f"sudo rm /var/lib/{IMAGE_PREFIX}-update.stamp",
                "sudo bootc upgrade",
                "sudo reboot"
            ])
            time.sleep(3.0)
            print("Waiting for server up...")
            while not ping():
                time.sleep(1.0)
        print("Waiting for update done...")
        while not stamp():
            time.sleep(1.0)

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--provision", action="store_true", help="keeps registry up for provisioning")
    parser.add_argument("--fast", action="store_true", help="builds with cache, updates bootc and apps")
    parser.add_argument("--apps", action="store_true", help="builds with cache, updates apps only")
    args = parser.parse_args()
    cfg = yaml.safe_load(open("bootc/config.yaml"))
    Path("bootc/build/tmp").mkdir(parents=True, exist_ok=True)
    Path("bootc/build/serv").mkdir(parents=True, exist_ok=True)

    with Registry() as reg:
        generate_bootc()
        generate_apps()
        reg.build(None, "bootc")
        for user in IMAGES:
            for img in IMAGES[user]:
                reg.build(user, img)
        update()
