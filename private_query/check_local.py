"""Verify the local private demo without printing its key or authenticated URL."""
import json
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen


def check():
    key=(Path.home()/'stock-query-private'/'access-token').read_text().strip()
    base='http://127.0.0.1:8767'
    def get(path, header=None):
        try:
            with urlopen(Request(base+path, headers=header or {}), timeout=10) as response:
                return response.status, response.read().decode('utf-8')
        except HTTPError as error:
            return error.code, ''
    missing,_=get('/api/quotes')
    wrong,_=get('/api/quotes?key=incorrect')
    authorized,payload=get('/api/quotes', {'Authorization':'Bearer '+key})
    html_status,html=get('/data?key='+key)
    assert missing==401 and wrong==401 and authorized==200 and html_status==200, 'Authentication check failed'
    data=json.loads(payload)
    assert data['data_kind']=='synthetic' and data['rows'][1]['volume']==0 and data['rows'][2]['volume'] is None
    assert key not in html and 'SCANNER-PRIVATE-DEMO-V1' in html
    print(json.dumps({'missing_key':missing,'wrong_key':wrong,'valid_key':authorized,
                      'private_html':html_status,'data_kind':data['data_kind'],
                      'verification_code':data['verification_code'],'returned':data['returned'],
                      'secret_printed':False}))


if __name__=='__main__':
    check()
