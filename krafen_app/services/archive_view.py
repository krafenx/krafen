"""Render the public HTML variants without starting the web server."""
import re


def without_archive(body: str) -> str:
    """Omit archive-only markup, styles and scripts before sending HTML."""
    for start, end in (("<!--VOD-->", "<!--/VOD-->"), ("/*VOD*/", "/*/VOD*/")):
        body = re.sub(re.escape(start) + ".*?" + re.escape(end), "", body, flags=re.S)
    for old, new in (
        ("стримы, записи и коллекции", "прямые эфиры Twitch и личные коллекции"),
        ("архив записей стримов, ", "прямые эфиры на Twitch, "), (" и архив VOD", " и коллекции"),
        ("<em>Каждый эфир остаётся в архиве</em> — с чатом и молниями за окном.", ""),
        ("стримы и записи", "прямые эфиры"),
        ('<div class="ghost">04</div>', '<div class="ghost">03</div>'),
        ('<div class="ghost">05</div>', '<div class="ghost">04</div>'),
        ('<div class="ghost">06</div>', '<div class="ghost">05</div>'),
        ('<a class="btn-ghost" href="https://twitch.tv/danonsha"',
         '<a class="btn-primary" href="/suggest">Предложить идею</a> <a class="btn-ghost" href="https://twitch.tv/danonsha"'),
        ("03 / личные списки", "02 / личные списки"),
        ("04 / на связи", "03 / на связи"), ("05 / поддержка", "04 / поддержка"),
        (" и записи стримов", ""), ("тайтлов, пройденных игр и <em>записей прямых эфиров</em>", "тайтлов и пройденных игр"),
        (" и VOD-архивом", ""), (" и сбоях Google Drive (сам <code>recorder.py</code> запускается на домашнем ПК)", ""),
        (" data-archive", ' hidden style="display:none"'),
        ('id="tab-vod-count"', 'hidden id="tab-vod-count"'),
    ):
        body = body.replace(old, new)
    return body
