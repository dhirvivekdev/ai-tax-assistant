#!/usr/bin/env bash
#
# deploy/setup-server.sh: turn a brand-new Ubuntu server into one that can run the app.
# Run it ONCE, as root, right after creating the server (see deploy/DEPLOY.md):
#
#   curl -fsSL https://raw.githubusercontent.com/dhirvivekdev/ai-tax-assistant/main/deploy/setup-server.sh -o setup.sh
#   less setup.sh        # read anything from the internet before running it as root
#   bash setup.sh
#
# Safe to run again: every step checks whether it has already been done.
#
# What it does, in order:
#   1. installs updates, and turns on automatic security updates
#   2. creates an ordinary user, "deploy", who logs in with your SSH key
#   3. locks SSH down: keys only, no passwords, no logging in as root
#   4. turns on the firewall: only SSH (22), HTTP (80) and HTTPS (443) get in
#   5. bans addresses that keep guessing at SSH (fail2ban)
#   6. adds 2 GB of swap, so a small server survives a memory spike
#   7. installs Docker from Docker's own repository
#   8. downloads the app's code into /home/deploy/app

set -euo pipefail   # stop at the first error, on unset variables, and on failed pipes

USER_NAME="${USER_NAME:-deploy}"
REPO_URL="${REPO_URL:-https://github.com/dhirvivekdev/ai-tax-assistant.git}"
APP_DIR="/home/$USER_NAME/app"

step() { printf '\n\033[1;34m== %s\033[0m\n' "$*"; }

if [ "$(id -u)" -ne 0 ]; then
    echo "Run this as root (log in as root, or use: sudo bash setup.sh)." >&2
    exit 1
fi
# Step 3 switches passwords off. Without a key already in place, that would lock you out.
if [ ! -s /root/.ssh/authorized_keys ]; then
    echo "root has no SSH key (/root/.ssh/authorized_keys is empty)." >&2
    echo "Add your public key first (deploy/DEPLOY.md, step 3), log in with it, then rerun." >&2
    exit 1
fi

step "1. Updates and automatic security updates"
export DEBIAN_FRONTEND=noninteractive        # never stop to ask questions
export NEEDRESTART_MODE=a                     # restart updated services without asking
apt-get update -q
apt-get upgrade -yq
apt-get install -yq ca-certificates curl git ufw fail2ban unattended-upgrades
# unattended-upgrades installs security fixes every day by itself.
cat > /etc/apt/apt.conf.d/20auto-upgrades <<'EOF'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
EOF
timedatectl set-timezone Asia/Kolkata         # log times in Indian time

step "2. User '$USER_NAME'"
if ! id "$USER_NAME" >/dev/null 2>&1; then
    # No password at all: this user can only log in with an SSH key.
    adduser --disabled-password --gecos "" "$USER_NAME"
fi
# Give them the same key root has, so you log in as them with the key you already use.
install -d -m 700 -o "$USER_NAME" -g "$USER_NAME" "/home/$USER_NAME/.ssh"
install -m 600 -o "$USER_NAME" -g "$USER_NAME" /root/.ssh/authorized_keys "/home/$USER_NAME/.ssh/authorized_keys"
# Allow admin commands (sudo) without a password, since the user has none. The SSH key
# is what proves who they are. This is how cloud images set up their default user too.
echo "$USER_NAME ALL=(ALL) NOPASSWD:ALL" > "/etc/sudoers.d/90-$USER_NAME"
chmod 440 "/etc/sudoers.d/90-$USER_NAME"

step "3. SSH: keys only, no root login"
# sshd uses the FIRST value it reads for each setting, and reads this folder in
# alphabetical order. "00-" comes before files like 50-cloud-init.conf, which some
# providers ship with PasswordAuthentication yes.
cat > /etc/ssh/sshd_config.d/00-hardening.conf <<'EOF'
PermitRootLogin no
PasswordAuthentication no
KbdInteractiveAuthentication no
EOF
sshd -t                                       # check the configuration before using it
systemctl reload ssh

step "4. Firewall"
ufw default deny incoming                     # nothing gets in...
ufw default allow outgoing
ufw allow OpenSSH                             # ...except SSH,
ufw allow 80/tcp                              # HTTP,
ufw allow 443/tcp                             # HTTPS
ufw allow 443/udp                             # and HTTP/3
ufw --force enable

step "5. fail2ban"
# Ubuntu's fail2ban watches SSH out of the box: 5 failed logins within 10 minutes and
# that address is blocked for 10 minutes. It cuts the noise from bots trying passwords.
systemctl enable --now fail2ban

step "6. Swap"
if ! grep -q /swapfile /proc/swaps; then      # the kernel's list of active swap
    fallocate -l 2G /swapfile
    chmod 600 /swapfile
    mkswap /swapfile
    swapon /swapfile
    echo '/swapfile none swap sw 0 0' >> /etc/fstab    # keep it after a reboot
fi

step "7. Docker"
if ! command -v docker >/dev/null 2>&1; then
    # Add Docker's signing key and repository, so apt installs and updates the real
    # thing (Ubuntu's own "docker.io" package lags behind).
    install -m 0755 -d /etc/apt/keyrings
    curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
    chmod a+r /etc/apt/keyrings/docker.asc
    # shellcheck source=/dev/null
    codename="$(. /etc/os-release && echo "${UBUNTU_CODENAME:-$VERSION_CODENAME}")"
    echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu $codename stable" \
        > /etc/apt/sources.list.d/docker.list
    apt-get update -q
    apt-get install -yq docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
fi
# Members of the docker group can run docker without sudo. Note that this is as
# powerful as root, which is fine for the one user who runs the app.
usermod -aG docker "$USER_NAME"

step "8. The app's code"
if [ ! -d "$APP_DIR/.git" ]; then
    sudo -u "$USER_NAME" git clone "$REPO_URL" "$APP_DIR"
fi

step "Done"
cat <<EOF
Before closing this window, check you can still get in:
open a NEW terminal on your PC and run   ssh $USER_NAME@<this server's IP>
Root login and passwords are now switched off; from now on you log in as $USER_NAME.

Next: deploy/DEPLOY.md, step 6 (create the .env file and start the app).
EOF
