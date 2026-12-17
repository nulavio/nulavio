# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.

## O seletor de perfis do engine (about:profilemanager), com perfis protegidos (#43).
## As mesmas palavras da página de desbloqueio do Shell (_locales: vault*).

nulavio-chooser-locked = Bloqueado
nulavio-chooser-headline = Este perfil está bloqueado
nulavio-chooser-explain = { $profile } mantém seus arquivos criptografados até você desbloquear.
nulavio-chooser-password = Senha do perfil
nulavio-chooser-recovery = Código de recuperação
nulavio-chooser-unlock = Desbloquear
nulavio-chooser-unlock-recovery = Desbloquear com o código
nulavio-chooser-use-keyring = Usar meu login do computador
nulavio-chooser-use-recovery = Usar o código de recuperação
nulavio-chooser-cancel = Cancelar
nulavio-chooser-back = Voltar
nulavio-chooser-open = Abrir { $profile }
nulavio-chooser-unlocking = Desbloqueando…
nulavio-chooser-no-master-key = O Nulavio não tem chave mestra: sem um dos jeitos de desbloquear deste perfil, ninguém consegue abri-lo, nem o Nulavio.
nulavio-chooser-wrong-password = Essa senha não desbloqueou o perfil.
nulavio-chooser-wrong-recovery = Esse código de recuperação não desbloqueou o perfil.
nulavio-chooser-recovery-malformed = Um código de recuperação tem 28 letras e números, em 7 grupos de 4.
nulavio-chooser-recovery-required = Este perfil não tem mais outro jeito de desbloquear. Digite o código de recuperação abaixo.
nulavio-chooser-keyring-unavailable = Seu login do computador não conseguiu desbloquear (o chaveiro do sistema não está disponível ou não tem mais a chave). Use a senha ou o código de recuperação.
nulavio-chooser-unavailable-headline = Perfis protegidos não estão disponíveis
nulavio-chooser-storage-missing = Falta neste computador o que os perfis protegidos precisam (gocryptfs e FUSE, ou libsodium). Instale e tente de novo.
nulavio-chooser-gone-headline = Este perfil não existe mais
nulavio-chooser-gone = Ele pode ter sido excluído. Nada foi alterado.
nulavio-chooser-unread-headline = Não foi possível ler este perfil
nulavio-chooser-unexpected = Algo deu errado. Nada foi alterado.
nulavio-chooser-left-open = Este perfil não passou na verificação do Nulavio ao ser desbloqueado, e o Nulavio não conseguiu fechar o perfil depois dessa verificação, então ele ficou aberto. Bloqueie o perfil ou verifique o que está montado na pasta dele.
nulavio-chooser-recovery-finished = A troca do código de recuperação que tinha ficado pela metade foi concluída: o código novo abre este perfil, o anterior não abre mais.
nulavio-chooser-recovery-undone = A troca do código de recuperação que tinha ficado pela metade foi desfeita: o código anterior ainda abre este perfil, o novo não. Para ter um novo, troque de novo nos métodos de desbloqueio do perfil.
nulavio-chooser-recovery-unsettled = Não foi possível concluir agora a troca do código de recuperação que tinha ficado pela metade: os dois códigos ainda abrem este perfil. Isso é tentado de novo na próxima vez que o perfil for desbloqueado.
nulavio-chooser-recovery-unknown = Não dá para saber se a troca do código de recuperação que tinha ficado pela metade foi concluída: o arquivo de chaves não pôde ser gravado nem lido de volta. Os métodos de desbloqueio do perfil mostram qual código ele tem.
nulavio-chooser-not-recorded = A alteração foi salva, mas não pôde ser registrada dentro do perfil. Bloqueie o perfil, se estiver aberto, e desbloqueie uma vez para registrá-la.
nulavio-chooser-locked-again = O perfil bloqueou de novo enquanto esta tela esperava. Desbloqueie outra vez.
nulavio-chooser-open-unread = O Nulavio não conseguiu saber se este perfil ainda está desbloqueado, então não o abriu.
nulavio-chooser-must-choose = Todos os perfis têm senha: o Nulavio mostra esta janela toda vez que inicia.
nulavio-chooser-agent-headline = Um agente usa esta janela
nulavio-chooser-agent-window = Abra outros perfis em uma das suas próprias janelas. Nada foi alterado.
nulavio-chooser-migrating-headline = A proteção deste perfil não terminou
nulavio-chooser-migrating = Os arquivos dele ainda estão guardados à parte: uma proteção está em andamento, ou uma foi interrompida e não pôde ser resolvida agora. Ele não é aberto até isso terminar. Tente de novo daqui a pouco.
nulavio-chooser-staging-refused-headline = Este perfil não foi aberto
nulavio-chooser-staging-refused = Nada foi apagado. { $entry } não foi reconhecido como o conjunto de arquivos deste perfil guardado à parte por uma proteção, então o Nulavio deixou tudo como está. Se nenhuma proteção deste perfil foi interrompida, primeiro desmonte { $entry }, se houver algo montado nele; depois mova-o para outro lugar, guarde-o e tente de novo. Se alguma foi interrompida, ou se você não sabe, não mova nada e veja “An interrupted protection” na documentação do Vault do Nulavio (https://github.com/nulavio/nulavio/blob/main/docs/architecture/vault-and-unlock.md#an-interrupted-protection).
nulavio-chooser-staging-unproven-headline = Este perfil não foi aberto
nulavio-chooser-staging-unproven = Nada foi apagado. Os registros de { $entry } batem com a proteção interrompida deste perfil, mas não foi possível confirmar que a cópia protegida ao lado (a pasta cujo nome termina em .vault) está completa, então o Nulavio deixou as duas como estão. Mantenha as duas pastas onde estão e não mova nenhuma delas: { $entry } pode ter a única cópia dos arquivos do perfil que ainda abre. Veja “An interrupted protection” na documentação do Vault do Nulavio (https://github.com/nulavio/nulavio/blob/main/docs/architecture/vault-and-unlock.md#an-interrupted-protection).
nulavio-chooser-profile-folder-refused-headline = Este perfil não foi aberto
nulavio-chooser-profile-folder-refused = Nada foi apagado. No lugar da pasta deste perfil, { $folder } é um arquivo, um link ou uma pasta de outro usuário, o que nenhuma proteção deixa ali; por isso { $entry }, ao lado, não foi tomado como o conjunto de arquivos deste perfil guardado à parte por uma proteção, e o Nulavio deixou tudo como está. Mover { $entry } para outro lugar não conserta { $folder }: não mova nada e veja “An interrupted protection” na documentação do Vault do Nulavio (https://github.com/nulavio/nulavio/blob/main/docs/architecture/vault-and-unlock.md#an-interrupted-protection).
nulavio-chooser-staging-mounted-inside-headline = Este perfil não foi aberto
nulavio-chooser-staging-mounted-inside = Nada foi apagado. { $entry } tem um sistema de arquivos montado em uma pasta dentro dele, por isso não foi tratado como o conjunto de arquivos deste perfil guardado à parte por uma proteção, e o Nulavio deixou tudo como está. Não mova nada, nem mesmo o sistema de arquivos montado, e veja “An interrupted protection” na documentação do Vault do Nulavio (https://github.com/nulavio/nulavio/blob/main/docs/architecture/vault-and-unlock.md#an-interrupted-protection).
nulavio-chooser-other-mount-headline = Este perfil não foi aberto
nulavio-chooser-other-mount = Outro sistema de arquivos (uma pasta de rede ou um bind mount, por exemplo) está montado na pasta deste perfil, { $folder }, então o Nulavio não abriu o perfil. Nada foi alterado. Desmonte o que estiver montado em { $folder } e tente de novo.
nulavio-chooser-busy-headline = Este perfil não foi aberto
nulavio-chooser-busy = Outra alteração deste perfil está em andamento (ele pode estar sendo bloqueado), então o Nulavio não o abriu. Nada foi alterado. Tente de novo daqui a pouco.
nulavio-chooser-helper-failed-headline = Este perfil não foi aberto
nulavio-chooser-helper-failed = As ferramentas do Nulavio não responderam, então o Nulavio não abriu este perfil. Nada foi alterado. Tente de novo.
nulavio-chooser-copy-guide = Copiar endereço do guia de recuperação
nulavio-chooser-guide-copied = Endereço copiado.
nulavio-chooser-guide-copy-failed = Não foi possível copiar o endereço.
