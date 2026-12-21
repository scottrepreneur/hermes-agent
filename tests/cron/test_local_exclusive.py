import hashlib
from unittest.mock import Mock
import pytest
from cron import local_build_owners as owners, scheduler_delivery as sd
from agent import report_delivery as rd

@pytest.mark.parametrize('answer', ['accepted', 'continue', 'retry', 'disabled', 'exception', 'no-key'])
@pytest.mark.parametrize('legacy', [True, False])
def test_exclusive(tmp_path, monkeypatch, answer, legacy):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    j = {'id':'fixture','deliver':'telegram:one','failure_deliver':'telegram:alt','execution_id':'run'}
    key = hashlib.sha256((str(tmp_path)+'\0fixture').encode()).hexdigest()
    monkeypatch.setattr(owners, 'OWNERS', {key: 'fixture'} if legacy else {})
    if not legacy:
        j['report_delivery'] = {'mode': 'replace', 'provider': 'wallabag', 'options': {'exclusive': True}}
    native = Mock(side_effect=AssertionError('native resolution'))
    monkeypatch.setattr(sd,'_resolve_delivery_targets',native)
    class Provider(rd.ReportDeliveryProvider):
        name='wallabag'
        calls=0
        def admit(self,envelope,options):
            self.calls+=1
            assert options['exclusive'] is True
            assert dict(envelope.target)['chat_id'] == ('wallabag' if legacy else j['id'])
            if answer == 'no-key': return rd.Admission('accepted')
            if answer=='exception': raise TimeoutError()
            return rd.Admission(answer,'local-custody')
    p=Provider()
    if answer!='disabled': rd.register_provider(p,scope=str(tmp_path))
    for target in ('telegram:one','telegram:two','local'):
        j['deliver']=target
        result=sd._deliver_result(j,'sample')
        assert (result is None)==(answer=='accepted')
        if answer!='accepted': assert j['_report_delivery_retry'] and j['_report_delivery_persisted']
    native.assert_not_called()
    assert p.calls==(0 if answer=='disabled' else 1)
    assert owners.lookup('other') is None
    native.side_effect=None;native.return_value=[]
    assert sd._deliver_result({'id':'other','deliver':'local'},'ordinary') is None
    native.assert_called_once()
    rd._reset_for_tests()
