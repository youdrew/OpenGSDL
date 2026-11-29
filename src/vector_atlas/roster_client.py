"""Optional roster embedding adapter."""
from opengsdl import providers
def status():
    return {'available':providers.available('roster'),'warm':False,'why':'Configure the roster provider'}
def embed_text(text):
    return providers.request('roster','POST','/embed/text',body={'text':text})
