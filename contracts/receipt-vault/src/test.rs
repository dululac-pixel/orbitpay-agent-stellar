#![cfg(test)]
use super::*;
use soroban_sdk::testutils::Address as _;

fn setup() -> (Env, ReceiptVaultClient<'static>, Address) {
    let env = Env::default();
    env.mock_all_auths();
    let contract_id = env.register(ReceiptVault, ());
    let client = ReceiptVaultClient::new(&env, &contract_id);
    let admin = Address::generate(&env);
    client.init(&admin);
    (env, client, admin)
}

#[test]
fn redeem_once_then_replay_rejected() {
    let (env, client, _admin) = setup();
    let payer = Address::generate(&env);
    let cid = String::from_str(&env, "0123456789abcdef");

    assert!(!client.is_redeemed(&cid));
    assert_eq!(client.count(), 0);

    assert!(client.redeem(&cid, &payer));
    assert!(client.is_redeemed(&cid));
    assert_eq!(client.count(), 1);
    assert_eq!(client.payer_of(&cid), Some(payer.clone()));

    // Replay: returns false, state unchanged.
    assert!(!client.redeem(&cid, &payer));
    assert_eq!(client.count(), 1);
}

#[test]
fn distinct_challenges_count_up() {
    let (env, client, _admin) = setup();
    let payer = Address::generate(&env);
    for cid in ["aaaaaaaaaaaaaaaa", "bbbbbbbbbbbbbbbb", "cccccccccccccccc"] {
        assert!(client.redeem(&String::from_str(&env, cid), &payer));
    }
    assert_eq!(client.count(), 3);
}

#[test]
#[should_panic(expected = "already initialized")]
fn double_init_panics() {
    let (env, client, _admin) = setup();
    let other = Address::generate(&env);
    client.init(&other);
}
