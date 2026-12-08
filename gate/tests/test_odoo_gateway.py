"""RpcOdooGateway against a stub of the JSON-RPC layer that answers like Odoo does."""
from bindery_gate.odoo import RpcOdooGateway


class StubRpc:
    def __init__(self, answers):
        self.answers = answers
        self.calls = []

    def execute(self, model, method, *args, **kwargs):
        self.calls.append((model, method, args, kwargs))
        return self.answers[(model, method)]


def test_empty_char_fields_come_back_as_none():
    rpc = StubRpc({
        ('bindery.backend', 'search'): [1],
        ('bindery.binding', 'search_read'): [{
            'id': 5, 'res_model': 'res.partner', 'res_id': 30, 'remote_model': 'Contacts',
            'remote_id': 'C-1', 'odoo_hash': False, 'remote_hash': 'abc',
        }],
    })
    binding = RpcOdooGateway(rpc).find_binding('crm', remote_id='C-1')
    assert (binding.odoo_hash, binding.remote_hash) == (None, 'abc')


def test_writes_carry_the_skip_context():
    rpc = StubRpc({('res.partner', 'write'): True})
    RpcOdooGateway(rpc).write('res.partner', 7, {'name': 'x'}, skip_backend='crm')
    assert rpc.calls[0][3] == {'context': {'bindery_skip': 'crm'}}
