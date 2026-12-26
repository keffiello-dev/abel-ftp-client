from .publication import remote_hash

def verify_remote_sha256(path,expected_hash,factory,cancel):
    adapter=factory(cancel)
    try:return remote_hash(adapter,path,cancel)==expected_hash
    finally:adapter.close()
