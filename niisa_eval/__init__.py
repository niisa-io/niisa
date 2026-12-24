# SPDX-License-Identifier: AGPL-3.0-only


import pickle as _pickle


class _Unpickler(_pickle.Unpickler):
    """Loads state saved before the rename to Niisa: molap_ref and molap_eval classes."""

    def find_class(self, module, name):
        for old, new in (("molap_ref", "niisa_ref"), ("molap_eval", "niisa_eval")):
            if module == old or module.startswith(old + "."):
                module = new + module[len(old):]
        return super().find_class(module, name)


def load_pickle(handle):
    return _Unpickler(handle).load()
