"""Passive MO2 declarations. No feature lookup, filesystem access or cached authority."""

SE_INIS = ('skyrim.ini', 'skyrimprefs.ini', 'skyrimcustom.ini')


def is_skyrim_se(name):
    # validShortNames includes download aliases, even for a different game.
    return type(name) is str and name.isascii() and name.lower() == 'skyrimse'


def load_order_mechanism(game, mobase=None):
    """Match the native enum itself, including MO2 2.5.2's two spellings."""
    try:
        value = game.loadOrderMechanism()
        enum = type(value)
        if enum.__name__ != 'LoadOrderMechanism' or getattr(mobase, 'LoadOrderMechanism', enum) is not enum:
            return None
        # Refuse overlapping members or contradictory aliases.
        match = None
        for name, alias in (('PluginsTxt', 'PLUGINS_TXT'), ('FileTime', 'FILE_TIME'), ('None', 'NONE')):
            member = getattr(enum, name, None)
            alternate = getattr(enum, alias, member)
            if member is not None and member != alternate:
                return None
            if value == alternate:
                if match is not None:
                    return None
                match = name
        return match
    except Exception:
        return None


def game_support(game, mobase=None):
    """Internal only. Sanitize the native short name before displaying it."""
    try:
        short = game.gameShortName()
    except Exception:
        short = None
    # Other games may inspect the executable when queried for their mode.
    se = is_skyrim_se(short)
    mode = load_order_mechanism(game, mobase) if se else None
    reason = None
    if not se:
        reason = 'Changes support Skyrim SE only'
    elif mode != 'PluginsTxt':
        reason = 'Skyrim SE changes require the PluginsTxt load order mechanism'
    return {'game': short if type(short) is str else None, 'load_order_mechanism': mode,
            'supported': reason is None, 'reason': reason}


def write_support(organizer, mobase):
    try:
        game = organizer.managedGame()
    except Exception:
        game = None
    return game_support(game, mobase)


def require_write_context(organizer, mobase, expected_game=None):
    support = write_support(organizer, mobase)
    if not support['supported']:
        raise ValueError(support['reason'])
    if expected_game is not None and (not is_skyrim_se(expected_game) or support['game'] != expected_game):
        raise ValueError('Managed game changed since the snapshot')
    return support['game'], support['load_order_mechanism']


def declaration_inis(short):
    """Reviewed game plugins only. This allowlist never grants profile access."""
    if is_skyrim_se(short):
        return SE_INIS
    if type(short) is str and short.isascii() and short.lower() == 'skyrim':
        return ('skyrim.ini', 'skyrimprefs.ini')
    return None
