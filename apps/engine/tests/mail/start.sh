#!/bin/sh
# Starts a real mail server for test_mailbox: IMAP over TLS on port 10993 with a certificate of its own. Needs root and Dovecot 2.3.
set -e
umask 022
D=${1:-/tmp/peter-mail}
mkdir -p "$D/mail" "$D/run"
openssl req -x509 -newkey rsa:2048 -nodes -days 30 -subj /CN=localhost -addext "subjectAltName=DNS:localhost" \
  -keyout "$D/key.pem" -out "$D/cert.pem" 2>/dev/null
id vmail >/dev/null 2>&1 || useradd --system --no-create-home vmail
chown -R vmail "$D/mail"
echo 'reader:{PLAIN}only-for-this-test' > "$D/users"
cat > "$D/dovecot.conf" <<C
protocols = imap
base_dir = $D/run
log_path = $D/log
listen = 127.0.0.1
ssl = required
ssl_cert = <$D/cert.pem
ssl_key = <$D/key.pem
mail_location = maildir:$D/mail/%u
passdb {
  driver = passwd-file
  args = $D/users
}
userdb {
  driver = static
  args = uid=vmail gid=nogroup home=$D/mail/%u
}
service imap-login {
  inet_listener imap {
    port = 0
  }
  inet_listener imaps {
    port = 10993
  }
}
C
chmod 755 "$D" "$D/mail"
dovecot -c "$D/dovecot.conf"
