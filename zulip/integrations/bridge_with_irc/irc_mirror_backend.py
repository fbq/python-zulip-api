import logging
import ssl
import sys
import threading
import time
from typing import Any, Dict, Optional

import requests

import irc.bot
import irc.connection
import irc.strings
from irc.client import Event, ServerConnection, ip_numstr_to_quad, is_channel


class IRCBot(irc.bot.SingleServerIRCBot):
    def __init__(
        self,
        zulip_client: Any,
        stream: str,
        topic: str,
        channel: irc.bot.Channel,
        nickname: str,
        server: str,
        nickserv_password: str = "",
        port: int = 6667,
        sasl_password: Optional[str] = None,
    ) -> None:
        self.channel: irc.bot.Channel = channel
        self.zulip_client = zulip_client
        self.stream = stream
        self.topic = topic
        self.IRC_DOMAIN = server
        self.nickserv_password = nickserv_password
        # Make sure the bot is subscribed to the stream
        self.check_subscription_or_die()
        # Initialize IRC bot after proper connection to Zulip server has been confirmed.
        if sasl_password is not None:
            irc.bot.SingleServerIRCBot.__init__(
                self, [(server, port, sasl_password)], nickname, nickname, sasl_login=nickname
            )
        else:
            ssl_context = ssl.create_default_context()
            ssl_factory = irc.connection.Factory(
                wrapper=lambda sock: ssl_context.wrap_socket(sock, server_hostname=server)
            )
            irc.bot.SingleServerIRCBot.__init__(
                self, [(server, port)], nickname, nickname, connect_factory=ssl_factory
            )

    def zulip_sender(self, sender_string: str) -> str:
        nick = sender_string.split("!")[0]
        return nick + "@" + self.IRC_DOMAIN

    def check_subscription_or_die(self) -> None:
        resp = self.zulip_client.get_subscriptions()
        if resp["result"] != "success":
            print("ERROR: {}".format(resp["msg"]))
            sys.exit(1)
        subs = [s["name"] for s in resp["subscriptions"]]
        if self.stream not in subs:
            print(
                f"The bot is not yet subscribed to stream '{self.stream}'. Please subscribe the bot to the stream first."
            )
            sys.exit(1)

    def _send_to_zulip(self, message: Dict[str, Any], max_retries: int = 3) -> None:
        for attempt in range(max_retries):
            try:
                print(self.zulip_client.send_message(message))
                return
            except (requests.exceptions.Timeout, requests.exceptions.SSLError):
                if attempt < max_retries - 1:
                    print(
                        f"Timed out sending message to Zulip (attempt {attempt + 1}/{max_retries}), retrying in 5s..."
                    )
                    time.sleep(5)
                else:
                    print(
                        f"ERROR: Failed to send message to Zulip after {max_retries} attempts: {message}"
                    )

    def on_nicknameinuse(self, c: ServerConnection, e: Event) -> None:
        c.nick(c.get_nickname().replace("_zulip", "__zulip"))

    def on_welcome(self, c: ServerConnection, e: Event) -> None:
        if len(self.nickserv_password) > 0:
            c.privmsg("NickServ", f"identify {self.nickserv_password}")
            # Channel join will happen in on_privnotice once NickServ confirms
        else:
            c.join(self.channel)

    def on_join(self, c: ServerConnection, e: Event) -> None:
        # Only react to our own join, not other users joining
        if e.source.split("!")[0] != c.get_nickname():
            return

        def forward_to_irc(msg: Dict[str, Any]) -> None:
            not_from_zulip_bot = msg["sender_email"] != self.zulip_client.email
            if not not_from_zulip_bot:
                # Do not forward echo
                return
            is_a_stream = msg["type"] == "stream"
            if is_a_stream:
                in_the_specified_stream = msg["display_recipient"] == self.stream
                at_the_specified_subject = msg["subject"].casefold() == self.topic.casefold()
                if in_the_specified_stream and at_the_specified_subject:
                    content = msg["content"].strip()
                    if content.startswith("!"):
                        threading.Thread(
                            target=self._handle_zulip_command,
                            args=(content, self.stream, self.topic),
                            daemon=True,
                        ).start()
                        return
                    msg["content"] = "@**{}**: ".format(msg["sender_full_name"]) + msg["content"]
                    send = lambda x: c.privmsg(self.channel, x)
                else:
                    return
            else:
                content = msg["content"].strip()
                if content.startswith("!"):
                    threading.Thread(
                        target=self._handle_zulip_command,
                        kwargs={"command": content, "sender_email": msg["sender_email"]},
                        daemon=True,
                    ).start()
                    return
                recipients = [
                    u["short_name"]
                    for u in msg["display_recipient"]
                    if u["email"] != msg["sender_email"]
                ]
                if len(recipients) == 1:
                    send = lambda x: c.privmsg(recipients[0], x)
                else:
                    send = lambda x: c.privmsg_many(recipients, x)
            for line in msg["content"].split("\n"):
                send(line)

        z2i = threading.Thread(target=self.zulip_client.call_on_each_message, args=(forward_to_irc,), daemon=True)
        z2i.start()

    def on_privnotice(self, c: ServerConnection, e: Event) -> None:
        nick = e.source.split("!")[0] if e.source else ""
        msg = e.arguments[0] if e.arguments else ""
        if nick.lower() == "nickserv" and (
            "you are now identified" in msg.lower()
            or "you are already identified" in msg.lower()
            or "successfully identified" in msg.lower()
            or "password accepted" in msg.lower()
        ):
            c.join(self.channel)

    def on_privmsg(self, c: ServerConnection, e: Event) -> None:
        content = e.arguments[0]
        sender = self.zulip_sender(e.source)
        if sender.endswith("_zulip@" + self.IRC_DOMAIN):
            return

        nick = e.source.split("!")[0]
        if content.strip().startswith("!who"):
            parts = content.strip().split(None, 1)
            query = parts[1] if len(parts) > 1 else None
            threading.Thread(
                target=self._handle_who_command, args=(c, nick, query), daemon=True
            ).start()
            return
        if content.strip() == "!help":
            self._handle_help_command(c, nick)
            return

        # Forward the PM to Zulip in a thread to avoid blocking the IRC event loop
        def send() -> None:
            self._send_to_zulip(
                {
                    "sender": sender,
                    "type": "private",
                    "to": "username@example.com",
                    "content": content,
                }
            )

        threading.Thread(target=send, daemon=True).start()

    def _handle_zulip_command(
        self,
        command: str,
        stream: Optional[str] = None,
        topic: Optional[str] = None,
        sender_email: Optional[str] = None,
    ) -> None:
        cmd_parts = command.strip().split(None, 1)
        cmd = cmd_parts[0].lower()

        if cmd == "!who":
            query = cmd_parts[1].strip() if len(cmd_parts) > 1 else None
            channel_obj = self.channels.get(irc.strings.IRCFoldedCase(self.channel))
            if channel_obj is None:
                content = f"Not currently joined to {self.channel}."
            elif query:
                matched = sorted(u for u in channel_obj.users() if query.lower() in u.lower())
                if matched:
                    content = f"IRC users matching '{query}': {', '.join(matched)}"
                else:
                    content = f"No IRC users found matching '{query}'."
            else:
                users = sorted(channel_obj.users())
                if users:
                    content = f"IRC users in {self.channel} ({len(users)}): {', '.join(users)}"
                else:
                    content = f"No users currently in {self.channel}."
        elif cmd == "!help":
            content = (
                "**Available commands:**\n"
                "- `!who` — List users currently in the IRC channel.\n"
                "- `!who <name>` — Search for an IRC user by nick (case-insensitive).\n"
                "- `!help` — Show this help message."
            )
        else:
            return

        if sender_email is not None:
            self._send_to_zulip({"type": "private", "to": sender_email, "content": content})
        else:
            self._send_to_zulip({"type": "stream", "to": stream, "subject": topic, "content": content})

    def _handle_help_command(self, c: ServerConnection, target: str) -> None:
        commands = [
            ("!who", "List all active/idle users on Zulip."),
            ("!who <name>", "Search for a Zulip user by name (case-insensitive)."),
            ("!help", "Show this help message."),
        ]
        for cmd, desc in commands:
            c.privmsg(target, f"{cmd} — {desc}")

    def _handle_who_command(
        self, c: ServerConnection, target: Optional[str] = None, query: Optional[str] = None
    ) -> None:
        if target is None:
            target = self.channel

        presence_resp = self.zulip_client.get_realm_presence()
        if presence_resp["result"] != "success":
            c.privmsg(target, "ERROR: Could not fetch presence data from Zulip.")
            return

        users_resp = self.zulip_client.get_users()
        if users_resp["result"] != "success":
            c.privmsg(target, "ERROR: Could not fetch user list from Zulip.")
            return

        if query:
            # Search mode: substring match on full name, show status for each match
            q = query.lower()
            matched = []
            for u in users_resp["members"]:
                if u.get("is_bot", False):
                    continue
                if q not in u["full_name"].lower():
                    continue
                pdata = presence_resp["presences"].get(u["email"], {})
                status = pdata.get("aggregated", {}).get("status", "offline")
                matched.append((u["full_name"], status))

            if not matched:
                c.privmsg(target, f"No Zulip users found matching '{query}'.")
                return
            for name, status in sorted(matched):
                c.privmsg(target, f"{name}: {status}")
            return

        # No query: list all active/idle users
        email_to_name = {
            u["email"]: u["full_name"]
            for u in users_resp["members"]
            if not u.get("is_bot", False)
        }

        active, idle = [], []
        for email, data in presence_resp["presences"].items():
            status = data.get("aggregated", {}).get("status", "offline")
            if status not in ("active", "idle"):
                continue
            name = email_to_name.get(email, email)
            (active if status == "active" else idle).append(name)

        if not active and not idle:
            c.privmsg(target, "No users currently active or idle on Zulip.")
            return

        for label, names in (("Active", active), ("Idle", idle)):
            if not names:
                continue
            header = f"{label} ({len(names)}): "
            line = header
            for name in sorted(names):
                chunk = name + ", "
                # Stay well under IRC's 512-byte message limit
                if len(line) + len(chunk) > 400:
                    c.privmsg(target, line.rstrip(", "))
                    line = header
                line += chunk
            c.privmsg(target, line.rstrip(", "))

    def on_pubmsg(self, c: ServerConnection, e: Event) -> None:
        content = e.arguments[0]
        sender = self.zulip_sender(e.source)
        if sender.endswith("_zulip@" + self.IRC_DOMAIN):
            return

        if content.strip().startswith("!who"):
            parts = content.strip().split(None, 1)
            query = parts[1] if len(parts) > 1 else None
            threading.Thread(
                target=self._handle_who_command, args=(c, None, query), daemon=True
            ).start()
            return
        if content.strip() == "!help":
            self._handle_help_command(c, self.channel)
            return

        # Forward the stream message to Zulip in a thread to avoid blocking the IRC event loop
        def send() -> None:
            self._send_to_zulip(
                {
                    "type": "stream",
                    "to": self.stream,
                    "subject": self.topic,
                    "content": f"**{sender}**: {content}",
                }
            )

        threading.Thread(target=send, daemon=True).start()

    def on_action(self, c: ServerConnection, e: Event) -> None:
        content = e.arguments[0]
        sender = self.zulip_sender(e.source)
        if sender.endswith("_zulip@" + self.IRC_DOMAIN):
            return

        message = f"* **{sender}** {content}"

        if is_channel(e.target):
            def send() -> None:
                self._send_to_zulip(
                    {
                        "type": "stream",
                        "to": self.stream,
                        "subject": self.topic,
                        "content": message,
                    }
                )
        else:
            def send() -> None:
                self._send_to_zulip(
                    {
                        "sender": sender,
                        "type": "private",
                        "to": "username@example.com",
                        "content": message,
                    }
                )

        threading.Thread(target=send, daemon=True).start()

    def on_dccmsg(self, c: ServerConnection, e: Event) -> None:
        c.privmsg("You said: " + e.arguments[0])

    def on_dccchat(self, c: ServerConnection, e: Event) -> None:
        if len(e.arguments) != 2:
            return
        args = e.arguments[1].split()
        if len(args) == 4:
            try:
                address = ip_numstr_to_quad(args[2])
                port = int(args[3])
            except ValueError:
                return
            self.dcc_connect(address, port)

    def on_error(self, c: ServerConnection, e: Event) -> None:
        logging.error("error from server: %s", e.target)
