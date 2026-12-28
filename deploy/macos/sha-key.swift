// SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
// Copyright (C) 2026 Axxlabs Limited
//
// sha-key-se seal < key > sealed      sha-key-se open < sealed > key
// Compiled and installed root-owned at /usr/local/libexec/sha-key-se by deploy/macos/setup-key.sh.

import CryptoKit
import Foundation
import Security

struct Sealed: Codable {
    let enclaveKey: Data
    let peer: Data
    let box: Data
}

func fail(_ message: String) -> Never {
    FileHandle.standardError.write(Data("sha-key-se: \(message)\n".utf8))
    exit(1)
}

func boxKey(_ secret: SharedSecret) -> SymmetricKey {
    secret.hkdfDerivedSymmetricKey(using: SHA256.self, salt: Data(), sharedInfo: Data("sha-key-se-v1".utf8), outputByteCount: 32)
}

let input = FileHandle.standardInput.readDataToEndOfFile()
do {
    switch CommandLine.arguments.dropFirst().first {
    case "seal":
        guard SecureEnclave.isAvailable, !input.isEmpty else { fail("no Secure Enclave, or no key on stdin") }
        guard let access = SecAccessControlCreateWithFlags(nil, kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly, .privateKeyUsage, nil) else { fail("no access control") }
        let enclave = try SecureEnclave.P256.KeyAgreement.PrivateKey(accessControl: access)
        let peer = P256.KeyAgreement.PrivateKey()
        let box = try ChaChaPoly.seal(input, using: boxKey(try peer.sharedSecretFromKeyAgreement(with: enclave.publicKey)))
        let sealed = Sealed(enclaveKey: enclave.dataRepresentation, peer: peer.publicKey.x963Representation, box: box.combined)
        FileHandle.standardOutput.write(try JSONEncoder().encode(sealed))
    case "open":
        let sealed = try JSONDecoder().decode(Sealed.self, from: input)
        let enclave = try SecureEnclave.P256.KeyAgreement.PrivateKey(dataRepresentation: sealed.enclaveKey)
        let peer = try P256.KeyAgreement.PublicKey(x963Representation: sealed.peer)
        let box = try ChaChaPoly.SealedBox(combined: sealed.box)
        FileHandle.standardOutput.write(try ChaChaPoly.open(box, using: boxKey(try enclave.sharedSecretFromKeyAgreement(with: peer))))
    default:
        fail("usage: sha-key-se seal|open")
    }
} catch {
    fail("\(error)")
}
