"""Local-operator-only first account invitation; never exposed as an HTTP issuer."""
from urllib.parse import urlencode

from cloud_storage.identity.app import canonical_email
from cloud_storage.identity.store import digest, token


def invite_owner(app, email):
    config, store = app.state.config, app.state.store
    email = canonical_email(email)
    if email not in config.emails:
        raise ValueError('Owner email must be explicitly allowed in the private pilot')
    with store.db() as db:
        row = db.execute('SELECT * FROM accounts WHERE email=?', (email,)).fetchone()
        if row and row['verified']:
            return False
        if row is None:
            uid = token()
            db.execute('INSERT INTO accounts(id,email,name,password) VALUES(?,?,?,?)',
                (uid, email, 'Владелец', store.hasher.hash(token())))
        else:
            uid = row['id']
        value = store.action(db, uid, 'bootstrap', ttl=86400)
    if not store.limit('email-total',100,86400) or not store.limit('email-target:'+digest(email),10,86400):
        raise ValueError('Private pilot email limit reached')
    config.mailer(email,'bootstrap',config.origin+'/account/#'+urlencode({'action':'bootstrap','token':value}))
    return True
