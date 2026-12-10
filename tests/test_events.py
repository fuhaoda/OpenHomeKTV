import json
import threading
import unittest

from lib import events


class Socket:
    def __init__(self, fail=False):
        self.fail = fail
        self.messages = []

    def send(self, message):
        if self.fail:
            raise BrokenPipeError('Disconnected test phone')
        self.messages.append(json.loads(message))


class BrowserEventTests(unittest.TestCase):
    def tearDown(self):
        for client_id in list(events.ip2websock):
            events.unregister_client(client_id)

    def test_one_disconnected_phone_cannot_interrupt_other_phones(self):
        broken_id = events.register_client(Socket(fail=True), 'phone1')
        good = Socket()
        good_id = events.register_client(good, 'phone2')
        payload = {'type': 'queue', 'data': [{'title': 'Don\'t Stop "唱歌"', 'user': '<Singer>'}]}
        events.broadcast(payload)
        self.assertFalse(events.flush_client(broken_id))
        self.assertTrue(events.flush_client(good_id))
        self.assertEqual(good.messages, [payload])
        self.assertNotIn(broken_id, events.ip2websock)

    def test_two_tabs_on_one_phone_have_independent_lifetimes(self):
        first, second = Socket(), Socket()
        first_id = events.register_client(first, 'same-ip')
        second_id = events.register_client(second, 'same-ip')
        self.assertNotEqual(first_id, second_id)
        events.unregister_client(first_id)
        events.broadcast({'type': 'queue', 'data': []})
        self.assertTrue(events.flush_client(second_id))
        self.assertEqual(len(second.messages), 1)
        self.assertIn(second_id, events.ip2websock)

    def test_notifications_are_data_and_only_reach_the_target_phone(self):
        first, second = Socket(), Socket()
        first_id = events.register_client(first, 'first')
        second_id = events.register_client(second, 'second')
        events.flash('唱歌 "hello" Don\'t', 'is-success', client_ip='first')
        self.assertTrue(events.flush_client(first_id))
        self.assertTrue(events.flush_client(second_id))
        self.assertEqual(first.messages[0]['type'], 'notification')
        self.assertEqual(first.messages[0]['data']['message'], '唱歌 "hello" Don\'t')
        self.assertEqual(second.messages, [])

    def test_registering_during_broadcast_does_not_mutate_the_iteration(self):
        added = Socket()
        class RegisteringSocket(Socket):
            def send(self, message):
                super().send(message)
                events.register_client(added, 'new-phone')
        original_id = events.register_client(RegisteringSocket(), 'original')
        events.broadcast({'type': 'queue', 'data': []})
        events.flush_client(original_id)
        events.broadcast({'type': 'queue', 'data': []})
        for client_id, socket in list(events.ip2websock.items()):
            if socket is added:
                events.flush_client(client_id)
        self.assertEqual(len(added.messages), 1)

    def test_slow_phone_cannot_block_broadcast_or_a_new_phone(self):
        sending = threading.Event()
        release = threading.Event()

        class SlowSocket(Socket):
            def send(self, message):
                sending.set()
                release.wait(2)
                super().send(message)

        slow_id = events.register_client(SlowSocket(), 'phone')
        events.broadcast({'type': 'nowplaying', 'data': {}})
        handler = threading.Thread(target=events.flush_client, args=(slow_id,))
        handler.start()
        try:
            self.assertTrue(sending.wait(1))
            reopened = Socket()
            reopened_id = events.register_client(reopened, 'phone')
            event = {'type': 'queue', 'data': []}
            events.broadcast(event)
            self.assertTrue(events.flush_client(reopened_id))
            self.assertEqual(reopened.messages, [event])
            self.assertTrue(handler.is_alive())
        finally:
            release.set()
            handler.join(2)

    def test_slow_phone_outbox_is_bounded(self):
        client_id = events.register_client(Socket(), 'phone')
        message = {'type': 'nowplaying', 'data': {}}
        for _ in range(events._OUTBOX_SIZE):
            self.assertTrue(events.send_client(client_id, message))
        self.assertFalse(events.send_client(client_id, message))
        self.assertFalse(events.flush_client(client_id))


if __name__ == '__main__':
    unittest.main()
