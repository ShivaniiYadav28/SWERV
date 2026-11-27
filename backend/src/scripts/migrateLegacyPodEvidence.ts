import '../config/loadEnv.js';
import mongoose from 'mongoose';
import { migrateLegacyPodEvidence, assertRequiredCollectionsExist, updateLegacyFileMetadata, uploadLegacyObject, configureMigrationModels, migrationConnectionOptions, parseMigrationArguments, safeLegacyMigrationFailureMessage, type LegacyPodRecord } from '../services/podLegacyMigration.js';
import {
  readPodImage,
  storePodImage,
  validatePodStorageConfiguration,
  type PodFileType,
  type StoredPodFile,
} from '../services/podStorageService.js';

async function* noLegacyRecords(): AsyncGenerator<LegacyPodRecord> {}

async function main(): Promise<void> {
  const options = parseMigrationArguments(process.argv.slice(2));
  const { apply } = options;
  const target = options.dispatchId
    ? {
        dispatchId: new mongoose.Types.ObjectId(options.dispatchId),
        ...(options.podId ? { podId: new mongoose.Types.ObjectId(options.podId) } : {}),
      }
    : undefined;
  if (apply) {
    if (process.env.POD_STORAGE_PROVIDER?.trim() !== 's3') {
      throw new Error('Set POD_STORAGE_PROVIDER=s3 before applying the migration.');
    }
    validatePodStorageConfiguration();
  }

  const mongoUri = process.env.MONGO_URI?.trim();
  if (!mongoUri || mongoUri === 'your_mongodb_connection_string') {
    throw new Error('MONGO_URI is required to inspect legacy POD metadata.');
  }

  configureMigrationModels(mongoose, []);
  const { ProofOfDelivery, ProofOfDeliveryDraft } = await import('../models/ProofOfDelivery.js');
  const { DispatchRequest } = await import('../models/DispatchRequest.js');
  configureMigrationModels(mongoose, [
    ProofOfDelivery.schema,
    ProofOfDeliveryDraft.schema,
    DispatchRequest.schema,
  ]);

  await mongoose.connect(mongoUri, migrationConnectionOptions());
  try {
    const database = mongoose.connection.db;
    if (!database) throw new Error('MongoDB is not available.');

    const draftCollectionName = ProofOfDeliveryDraft.collection.collectionName;
    const proofCollectionName = ProofOfDelivery.collection.collectionName;
    const dispatchCollectionName = DispatchRequest.collection.collectionName;
    const existingCollections = await database
      .listCollections({}, { nameOnly: true })
      .toArray();
    assertRequiredCollectionsExist(
      existingCollections.map((collection) => collection.name),
      [draftCollectionName, proofCollectionName],
    );

    const drafts = database.collection<LegacyPodRecord>(draftCollectionName);
    const proofs = database.collection<LegacyPodRecord>(proofCollectionName);
    if (target) {
      const dispatchExists = await database
        .collection(dispatchCollectionName)
        .findOne({ _id: target.dispatchId }, { projection: { _id: 1 } });
      if (!dispatchExists) {
        throw new Error('The requested dispatch/POD record pair was not found.');
      }
      const targetFilter = {
        dispatchRequestId: target.dispatchId,
        ...(target.podId ? { _id: target.podId } : {}),
      };
      const matchingProofs = await proofs
        .find(targetFilter, { projection: { _id: 1, dispatchRequestId: 1 } })
        .limit(2)
        .toArray();
      if (matchingProofs.length !== 1) {
        throw new Error(
          matchingProofs.length === 0
            ? 'The requested dispatch/POD record pair was not found.'
            : 'The requested dispatch has multiple POD records; refusing targeted migration.',
        );
      }
    }
    const counts = await migrateLegacyPodEvidence(
      {
        records: (collection, selectedTarget) => {
          if (selectedTarget) {
            if (collection === 'drafts') return noLegacyRecords();
            return proofs.find({
              dispatchRequestId: selectedTarget.dispatchId,
              ...(selectedTarget.podId ? { _id: selectedTarget.podId } : {}),
            });
          }
          return collection === 'drafts' ? drafts.find({}) : proofs.find({});
        },
        readLocal: readPodImage,
        upload: (type, file, bytes) =>
          uploadLegacyObject(
            {
              readObject: (storageKey) => readPodImage({
                storageKey,
                storageProvider: 's3',
              }),
              upload: (fileType, legacyFile, contents, storageKey) =>
                storePodImage(fileType, legacyFile.fileName, legacyFile.contentType, contents, storageKey),
            },
            type,
            file,
            bytes,
          ),
        updateMetadata: async (collection, record, type, oldFile, newFile) => {
          const target = collection === 'drafts' ? drafts : proofs;
          return updateLegacyFileMetadata(target, record, type, oldFile, newFile);
        },
      },
      apply,
      target,
    );

    console.info(
      `${apply ? 'Migration complete' : 'Dry run complete'}: ` +
        `${counts.available} readable legacy files, ${counts.migrated} migrated, ` +
        `${counts.missing} missing, ${counts.invalid} invalid.`,
    );
    if (target) {
      console.info(
        `Target dispatch: #${target.dispatchId.toString().slice(-8).toUpperCase()} ` +
          `(${target.dispatchId.toString()}); POD record: ${target.podId?.toString() ?? 'unique record for dispatch'}.`,
      );
      console.info(`Targeted evidence plan: ${JSON.stringify(counts.files)}`);
      console.info('Targeted POD records selected: 1; drafts and all other POD records were skipped.');
    }
  } finally {
    await mongoose.disconnect();
  }
}

function reportSafeFailure(error: unknown): void {
  console.error(safeLegacyMigrationFailureMessage(error));
}

if (process.argv[1]?.replaceAll('\\', '/').endsWith('/migrateLegacyPodEvidence.js') ||
    process.argv[1]?.replaceAll('\\', '/').endsWith('/migrateLegacyPodEvidence.ts')) {
  main().catch((error: unknown) => {
    reportSafeFailure(error);
    process.exitCode = 1;
  });
}
