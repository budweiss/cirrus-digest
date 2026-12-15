import unittest
from unittest.mock import Mock
import bot_network_controls as b


class BotControls(unittest.TestCase):
    def message(self,text):return {'from':{'id':123},'chat':{'id':123,'type':'private'},'text':text}
    def test_owner_private_only(self):
        call=Mock()
        for message,chat in [(self.message('/block RIaaaaaaaaaa'),999),({'from':{'id':999},'chat':{'id':123,'type':'private'},'text':'/netstatus'},123),({'from':{'id':123},'chat':{'id':123,'type':'group'},'text':'/netstatus'},123)]:
            b.handle(message,chat,123,call)
        call.assert_not_called()
    def test_injection_and_wrong_id_refused(self):
        call=Mock()
        for text in ['/block 1.2.3.4','/pause RIaaaaaaaaaa;id','/resume RIaaaaaaaaaa','/block RIaaaaaaaaaa confirm','/pause RAaaaaaaaaaa','/netstatus extra']:
            b.handle(self.message(text),123,123,call)
        call.assert_not_called()
    def test_routing_and_confirmation(self):
        call=Mock(return_value={'action':'2Aaaaaaaaaaa','result':'verified_restore'})
        b.handle(self.message('/resume 2Aaaaaaaaaaa confirm'),123,123,call)
        call.assert_called_once_with('cumulus2',['resume','2Aaaaaaaaaaa','confirm'])
    def test_status_all_hosts(self):
        call=Mock(return_value={'host':'test','healthy':True,'controls_enabled':True})
        text=b.handle(self.message('/netstatus'),123,123,call)
        self.assertEqual(call.call_count,3);self.assertIn('healthy',text)


if __name__=='__main__':unittest.main()
