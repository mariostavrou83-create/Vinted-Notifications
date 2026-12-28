"""An existing shared-alert permission never grants MSJ spending authority."""
import asyncio
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import telegram_shared_alerts as shared
import telegram_shared_buy as group_buy
import vinted_autobuy
import vinted_buyer as buyer
import vinted_buying as buying
import vinted_owner_controls as owner
from vinted_purchase_control import payment_gate


class MSJSharedTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.group = shared.Group(-100, 123, 456, "test-group", 0)
        self.row = {"item_id": "789", "url": "https://example.com/items/789"}
        self.context = SimpleNamespace(bot=SimpleNamespace(
            username="TestBot", send_message=AsyncMock(), edit_message_reply_markup=AsyncMock(),
        ))
        self.selected = self.enterContext(patch.object(vinted_autobuy, "selected", return_value=True))
        self.enterContext(patch.object(shared, "current", return_value=self.group))
        self.lookup = self.enterContext(patch.object(shared, "lookup", return_value=self.row))
        self.enterContext(patch.object(owner, "private_owner", side_effect=lambda uid: uid == self.group.owner))
        self.enterContext(patch.object(group_buy, "queue_buy_failure", new_callable=AsyncMock))
        self.result = self.enterContext(patch.object(buying, "result", return_value=None))
        self.resolve = self.enterContext(patch.object(buying, "resolve_owned", return_value={"state": "paid"}))
        self.buy = self.enterContext(patch.object(buying, "buy", return_value={"state": "paid"}))

    def tap(self, sender, action="shared:buy", *, private=False):
        user = SimpleNamespace(id=sender, is_bot=False)
        chat = (SimpleNamespace(id=sender, type="private") if private
                else SimpleNamespace(id=self.group.chat, type="group"))
        message = SimpleNamespace(chat=chat, message_id=32, reply_text=AsyncMock())
        query = SimpleNamespace(id="offline", from_user=user, message=message, data=action,
                                answer=AsyncMock(), edit_message_text=AsyncMock())
        return SimpleNamespace(callback_query=query, effective_chat=chat, effective_user=user,
                               effective_message=message)

    async def test_partner_remains_group_member_but_cannot_use_old_purchase_buttons(self):
        for action in ("shared:buy", "shared:status", "shared:stop:" + "1" * 16,
                       "shared:resolve:got:" + "1" * 16, "shared:resolve:miss:" + "1" * 16):
            with self.subTest(action=action):
                update = self.tap(self.group.partner, action)
                self.assertTrue(shared.member(self.group, update.effective_chat, update.effective_user))
                await group_buy.callback(update, self.context)
                self.assertIn("owner", update.callback_query.answer.await_args.args[0])
        self.lookup.assert_not_called()
        self.result.assert_not_called()
        self.buy.assert_not_called()
        self.resolve.assert_not_called()
        self.context.bot.edit_message_reply_markup.assert_not_awaited()

    async def test_partner_private_status_and_existing_decisions_are_rejected(self):
        update = self.tap(self.group.partner, "status:purchase:miss:789:" + "1" * 16, private=True)
        with patch.object(owner, "pending_attempt") as pending:
            await owner.purchase_status_command(update, self.context)
            await owner.confirm_reminder(update, self.context)
            pending.assert_not_called()
        update.effective_message.reply_text.assert_not_awaited()
        self.result.assert_not_called()
        self.resolve.assert_not_called()

    async def test_mode_change_at_payment_gate_denies_previously_authorised_partner(self):
        self.selected.return_value = False
        blocked, submitted = Mock(), Mock()

        def prepare(row, *, progress):
            self.selected.return_value = True
            try:
                with payment_gate():
                    submitted()
            except buyer.BuyerError as error:
                blocked(error.reason)
                raise
            return {"state": "paid"}

        self.buy.side_effect = prepare
        await group_buy.callback(self.tap(self.group.partner), self.context)
        self.buy.assert_called_once()
        blocked.assert_called_once_with("cancelled")
        submitted.assert_not_called()

    async def test_owner_still_controls_group_purchase_and_private_status(self):
        passed = Mock()

        def prepare(row, *, progress):
            with payment_gate():
                passed()
            return {"state": "paid"}

        self.buy.side_effect = prepare
        await group_buy.callback(self.tap(self.group.owner), self.context)
        passed.assert_called_once()
        update = self.tap(self.group.owner, private=True)
        with patch.object(owner, "pending_attempt", return_value=None):
            await owner.purchase_status_command(update, self.context)
        update.effective_message.reply_text.assert_awaited_once()

    async def test_group_reports_only_the_verified_reason_for_a_stopped_purchase(self):
        for reason, expected in (
            ("inquiry_unavailable", "could not open checkout"),
            ("purchase_unverified", "did not confirm the purchase details"),
            ("forbidden", "declined this request"),
            ("security_challenge", "security check"),
            ("network", "connection to Vinted failed"),
            ("rate_limited", "asked us to wait"),
            ("api_cookie_scope", "reconnect Vinted"),
            ("item_sold", "already sold"),
            ("item_closed", "closed or hidden"),
        ):
            with self.subTest(reason=reason):
                self.context.bot.send_message.reset_mock()
                self.buy.return_value = {
                    "state": "failed_before_payment",
                    "reason": reason,
                    "message": "private response",
                }
                await group_buy.callback(self.tap(self.group.owner), self.context)
                self.context.bot.send_message.assert_awaited_once()
                text = self.context.bot.send_message.await_args.kwargs["text"]
                self.assertIn(expected, text)
                self.assertNotIn("private response", text)

    async def test_owner_can_confirm_existing_group_payment_without_new_buy(self):
        self.result.return_value = {"item_id": "789", "state": "unknown", "updated": 33.0}
        offer = owner.descriptor(self.result.return_value, from_status=True, shared_group=self.group)
        update = self.tap(self.group.owner, "shared:resolve:got:" + offer["token"])
        await group_buy.callback(update, self.context)
        self.resolve.assert_called_once_with("789", "33.0", "got", from_purchase_status=True,
                                             shared_group=self.group)
        self.buy.assert_not_called()

    async def test_slow_purchase_refreshes_same_card_without_starting_again(self):
        release = threading.Event()
        slow = asyncio.Event()
        self.result.return_value = {"state": "preparing", "updated": 0}
        displayed = []

        def purchase(row, *, progress):
            progress("checking_purchase")
            if not release.wait(5):
                raise AssertionError("Delayed card was not rendered")
            with payment_gate():
                self.result.return_value = {"state": "paying"}
            return {"state": "paid"}

        async def edit(**kwargs):
            buttons = kwargs["reply_markup"].inline_keyboard
            displayed.append(buttons)
            if group_buy.SLOW_SUFFIX in buttons[1][0].text:
                slow.set()

        self.buy.side_effect = purchase
        self.context.bot.edit_message_reply_markup.side_effect = edit
        with patch.object(group_buy, "SLOW_AFTER", 0.15):
            task = asyncio.create_task(
                group_buy.callback(self.tap(self.group.owner), self.context)
            )
            try:
                await asyncio.wait_for(slow.wait(), 3)
                self.assertTrue(
                    displayed[-1][-1][0].callback_data.startswith("shared:stop:")
                )
                self.assertEqual(
                    displayed[0][-1][0].callback_data,
                    displayed[-1][-1][0].callback_data,
                )
                self.assertFalse(task.done())
            finally:
                release.set()
                await task
        self.buy.assert_called_once()
        self.assertIn("Bought", displayed[-1][1][0].text)
        self.assertNotIn(group_buy.SLOW_SUFFIX, displayed[-1][1][0].text)
